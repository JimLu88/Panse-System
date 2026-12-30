"""Durable, single-writer shadow-finance pipeline. Never rewrites business data.

Capture -> pure calculation -> immutable shadow batch -> expected external
contract -> formula/readback/seal -> current-source check -> shadow pointer.
``adapter.prepare`` returns independently derived expected manifests before
``adapter.execute`` writes input rows. The adapter owns external idempotence and
unknown-result readback; every checkpoint is durable before the next write.
Only observation timestamps are excluded from source identity. Financial dates,
notes, source values and formula versions always participate in the hash.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl
from app.services import unified_finance_store as store
from app.services.unified_finance_engine import calculate, digest
from app.services.unified_finance_source import SOURCE_TABLES, build_snapshot
from app.services.unified_finance_notes import apply_notes


class ExternalAdapter(Protocol):
    def prepare(self, *, snapshot: dict, result: dict, batch: UnifiedFinanceBatch,
                state: dict, checkpoint: Callable[[dict], None]) -> dict: ...

    def execute(self, *, snapshot: dict, result: dict, batch: UnifiedFinanceBatch,
                state: dict, checkpoint: Callable[[dict], None]) -> dict: ...


class PipelineBusy(RuntimeError):
    pass


@contextmanager
def _writer_lock(path: str | Path | None):
    """OS-released lock survives neither process exit nor crashes; no stale PID guesses."""
    if path is None:
        from app.services.unified_finance_database import state_directory
        root = state_directory()
        path = root / "pipeline.lock"
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise PipelineBusy("unified_finance_writer_already_running") from exc
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def canonical_snapshot(raw: dict, note_revision: int) -> dict:
    # Only top-level capture metadata changes here. Source tables and normalized
    # facts are read-only downstream; copying their large archive is unnecessary.
    snapshot = dict(raw)
    # These are capture timings, not account/settlement/expense timestamps.
    for key in ("observed_at", "capture_started_at", "capture_finished_at"):
        snapshot.pop(key, None)
    snapshot["note_revision"] = note_revision
    return snapshot


IMPLEMENTATION_FILES = (
    "unified_finance_bridge.py",
    "unified_finance_cash_direction.py", "wanshifu_order_service.py",
    "unified_finance_calculation_center.py", "unified_finance_classification.py", "unified_finance_cost_tables.py",
    "unified_finance_historical_expenses.py", "unified_finance_platform_extras.py", "consumer_experience_fee.py", "promotion_statement.py", "promotion_payment_evidence.py",
    "verified_parts_cost.py", "unified_finance_purchase_evidence.py", "unified_finance_purchase_formulas.py",
    "unified_finance_monthly_bills.py",
    "purchase_cost_link_service.py", "order_financials.py", "legacy_order_evidence.py", "accessory_checklist_service.py",
    "unified_finance_settlement_evidence.py", "sales_tax_payment.py", "order_cost_service.py",
    "unified_finance_engine.py", "unified_finance_source.py", "unified_finance_pricing.py",
    "unified_finance_parameters.py", "unified_finance_income_policy.py", "unified_finance_cost_policy.py", "unified_finance_order_rules.py", "unified_finance_return_disposal.py",
    "unified_finance_custom_estimate.py", "custom_order_reconcile_service.py",
    "unified_finance_price_formulas.py", "unified_finance_formulas.py", "unified_finance_formula_extensions.py",
    "unified_finance_feishu.py", "unified_finance_adapter.py", "unified_finance_projection.py",
    "unified_finance_rolling.py", "unified_finance_schema.py", "unified_finance_notes.py",
    "unified_finance_pipeline.py", "unified_finance_store.py", "unified_finance_source_catalog.py",
    "unified_finance_directory.py", "unified_finance_catalog.py", "unified_finance_catalog_data.json",
    "unified_finance_runtime.py", "unified_finance_database.py", "unified_finance_triggers.py",
    "unified_finance_cases.py",
    "unified_finance_hash.py",
    "unified_finance_inventory.py", "unified_finance_inventory_bridge.py", "unified_finance_period_control.py",
    "unified_finance_checkpoint.py",
    "unified_finance_sharding.py", "unified_finance_formula_topology.py",
    "unified_finance_partition_directory.py",
)


def implementation_fingerprint() -> str:
    """Bind actual deployed calculator/formula code, including unchanged labels."""
    root = Path(__file__).resolve().parent
    return digest({name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in IMPLEMENTATION_FILES})


def _note_revision(db: Session) -> int:
    state = store.control(db, "publication", lock=True)
    return state.revision if state is not None else 0


def financial_freshness_identity(snapshot: dict) -> dict:
    """Money facts stay fresh even when task/health sampling changed meanwhile.

    The staged snapshot and external contract still bind the complete original
    source. This identity is only the pre-publication financial change guard.
    """
    # Digest consumers only read these values. Keep references rather than
    # duplicating the complete facts a second time during final freshness checks.
    identity = {key: snapshot.get(key) for key in
        ("normalized", "year", "scope", "months", "as_of", "fixed_cost_rules", "formula_version",
         "note_revision", "financial_source_version", "implementation_hash")}
    identity.update({key:snapshot.get(key) for key in
                     ('inventory_policy','inventory_evidence','inventory_previous','account_control_evidence','supplier_monthly_bill_evidence')})
    if "tables" in snapshot:
        from app.services.unified_finance_hash import financial_tables
        identity["financial_tables"] = financial_tables({key: snapshot["tables"].get(key) for key in SOURCE_TABLES})
        identity["settings"] = snapshot.get("settings")
    elif not snapshot.get("financial_source_version"):
        # Synthetic/older inputs have no independently scoped source digest.
        identity["source_version"] = snapshot.get("source_version")
    return identity


def _financial_result_identity(result: dict) -> dict:
    return {key: result.get(key) for key in ("datasets", "formula_rows", "formula_inputs",
        "totals", "can_publish", "formula_version", "engine_formula_version")}


def inventory_business_identity(snapshot):
    """Compare business inputs, implementation and notes, not prior outputs."""
    identity = financial_freshness_identity(snapshot)
    identity.pop('inventory_previous', None)
    return digest(identity)


def persist_inventory_baseline(db, snapshot, batch):
    """Keep the exact prior input so an unchanged rerun can reuse that basis."""
    payload = {'batch_id': batch.id, 'source_fingerprint': batch.source_manifest['fingerprint'],
        'business_input_hash': inventory_business_identity(snapshot),
        'inventory_previous': copy.deepcopy(snapshot.get('inventory_previous'))}
    payload['receipt_hash'] = digest(payload)
    key = f'inventory-baseline:{batch.id}'
    existing = store.control(db, key, lock=True)
    if existing is not None:
        if existing.payload != payload:
            raise ValueError('inventory_baseline_changed')
    else:
        db.add(UnifiedFinanceControl(key=key, revision=1, payload=payload))
        db.flush()


def persist_account_controls(db, snapshot, batch_id):
    """Save source checks beside this batch, preserving its canonical cash hash."""
    evidence = snapshot.get('account_control_evidence')
    if evidence is None:
        return []
    if (not isinstance(evidence, dict) or not isinstance(evidence.get('controls'), list)
            or not isinstance(evidence.get('expected_accounts'), list)):
        raise ValueError('account_control_evidence_invalid')
    from app.services.unified_finance_period_control import record_account_controls
    groups = {}
    for control in evidence['controls']:
        if not isinstance(control, dict) or not isinstance(control.get('month'), str):
            raise ValueError('account_control_evidence_invalid')
        groups.setdefault(control['month'], []).append(control)
    normalized = snapshot.get('normalized', {})
    if evidence['expected_accounts'] or normalized.get('accounts') or normalized.get('cash_events'):
        for month in snapshot.get('months') or [str(snapshot['as_of'])[:7]]:
            if month <= str(snapshot['as_of'])[:7]:
                groups.setdefault(month, [])
    return [record_account_controls(db, batch_id=batch_id, month=month,
        controls=controls, expected_accounts=evidence['expected_accounts'])
        for month, controls in sorted(groups.items())]


def _stamp() -> str:
    return datetime.now().astimezone().isoformat()


def _error_code(exc: Exception) -> str:
    # Do not persist tokens, request URLs, or arbitrary remote payloads.
    if type(exc).__name__=='FeishuError' and type(getattr(exc,'code',None)) is int:
        return 'feishu_error_'+str(exc.code)
    prefix = str(exc).split(":", 1)[0].strip()
    return prefix if re.fullmatch(r"[a-zA-Z0-9_ -]{1,120}", prefix) else type(exc).__name__


def run_status(db: Session, run_key: str) -> dict | None:
    row = store.control(db, "run:" + run_key)
    return copy.deepcopy(row.payload) if row is not None else None


def run_shadow(db: Session, *, capture: Callable[[], dict], adapter: ExternalAdapter | None = None,
               run_key: str | None = None, publish: bool = False, resume: bool = True,
               lock_path: str | Path | None = None, raise_on_error: bool = False) -> dict:
    """Commit only new shadow tables. Use a dedicated, clean SQLAlchemy session.

    ``publish=False`` can still verify external formulas when an adapter is
    supplied, but never changes the published pointer. An incomplete book may
    be exported for review; it is retained as a preview and cannot publish.
    A resumed run with changed source/notes is stale and does no external work.
    """
    run_key = run_key or "manual-" + uuid4().hex
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,110}", run_key):
        raise ValueError("invalid_run_key")
    if db.new or db.dirty or db.deleted:
        raise ValueError("pipeline_requires_clean_session")
    with _writer_lock(lock_path):
        record = store.control(db, "run:" + run_key, lock=True)
        if record is not None and not resume:
            raise ValueError("run_exists_use_resume_or_new_key")
        if record is None:
            record = UnifiedFinanceControl(key="run:" + run_key, revision=0,
                payload={"run_key": run_key, "state": "started", "mode": "shadow",
                         "production_unchanged": True, "created_at": _stamp(), "external": {}})
            db.add(record)
        state = copy.deepcopy(record.payload)

        def save(phase: str, **updates):
            state.update(updates)
            state.update(state=phase, updated_at=_stamp())
            record.payload = copy.deepcopy(state)
            record.revision += 1
            db.commit()

        def checkpoint(external_state: dict):
            if not isinstance(external_state, dict):
                raise ValueError("invalid_external_checkpoint")
            save(state["state"], external=copy.deepcopy(external_state))

        save(state["state"])
        try:
            if state.get("state") == "published":
                batch = db.get(UnifiedFinanceBatch, state.get("batch_id"))
                pointer = store.control(db, "publication")
                if batch is None or batch.status != "published":
                    raise ValueError("published_receipt_missing_batch")
                return {**state, "already_completed": True,
                        "is_current": bool(pointer and pointer.payload.get("batch_id") == batch.id)}

            raw = capture()
            notes = _note_revision(db)
            snapshot = canonical_snapshot(apply_notes(db, raw), notes)
            implementation_hash = implementation_fingerprint()
            snapshot["implementation_hash"] = implementation_hash
            if state.get("implementation_hash") and state["implementation_hash"] != implementation_hash:
                save("stale_formula", error_code="implementation_changed_recalculate", complete=False, published=False)
                return copy.deepcopy(state)
            source_hash = digest(snapshot)
            financial_hash = digest(financial_freshness_identity(snapshot))
            if state.get("source_hash") and state["source_hash"] != source_hash:
                save("stale_source", error_code="source_or_notes_changed_recalculate", complete=False)
                return copy.deepcopy(state)
            master_required = 'master_controls' in snapshot.get('normalized', {})
            result = calculate(snapshot)
            if result["input_hash"] != source_hash:
                raise ValueError("engine_input_identity_mismatch")
            save("captured", source_hash=source_hash, financial_hash=financial_hash, implementation_hash=implementation_hash,
                 formula_version=result["formula_version"],
                 engine_formula_version=result["engine_formula_version"],
                 captured_observed_at=raw.get("observed_at"), note_revision=notes,
                 cutoff=snapshot["as_of"], financial_complete=result["can_publish"],
                 exception_count=len(result["datasets"]["exceptions"]),
                 blocking_count=sum(1 for row in result["datasets"]["exceptions"] if row["blocking"]))
            del raw
            batch = store.stage(db, snapshot, result)
            persist_inventory_baseline(db, snapshot, batch)
            persist_account_controls(db, snapshot, batch.id)
            save("staged", batch_id=batch.id, result_set_hash=batch.result_hash,
                 calculation_hash=result["result_hash"], complete=False)
            if batch.status == "published":
                pointer = store.control(db, "publication")
                save("published", complete=True, published=True, already_completed=True,
                     is_current=bool(pointer and pointer.payload.get("batch_id") == batch.id))
                return copy.deepcopy(state)
            if adapter is None:
                save("preview_ready", reason="external_formula_adapter_not_supplied", complete=True,
                     published=False, publish_requested=publish)
                return copy.deepcopy(state)

            kwargs = {"snapshot": snapshot, "result": result, "batch": batch,
                      "state": state.setdefault("external", {}), "checkpoint": checkpoint}
            save("preparing_external")
            contract = adapter.prepare(**kwargs)
            store.bind_external_contract(db, batch.id, contract)
            save("external_prepared", external_contract=contract)
            # Resume always asks the adapter to read back its durable operation
            # ledger. This pipeline never retries a raw external create.
            kwargs["state"] = state.setdefault("external", {})
            save("executing_external")
            evidence = adapter.execute(**kwargs)
            if not isinstance(evidence, dict):
                raise ValueError("invalid_external_evidence")
            verification = copy.deepcopy(evidence)
            if evidence.get("state") != "passed" or type(evidence.get("difference_count")) is not int or evidence["difference_count"] != 0:
                batch.verification = {**batch.verification, **verification}
                save("verification_failed", verification=verification, complete=False, published=False)
                return copy.deepcopy(state)
            # A callback cannot replace the expected contract or stored results.
            for key, expected in contract.items():
                if evidence.get(key) != expected:
                    raise ValueError("external_contract_evidence_mismatch")
            if evidence.get("source_hash") != batch.source_manifest["fingerprint"]:
                raise ValueError("external_source_hash_mismatch")
            if evidence.get("result_set_hash") != batch.result_hash:
                raise ValueError("external_result_set_mismatch")
            save("external_verified", verification=verification)

            # The original input is already sealed in the batch archive. Keep
            # its comparison digest, not another full live object graph while
            # independently recapturing and recalculating all current facts.
            original_result_hash = digest(_financial_result_identity(result))
            original_can_publish = result["can_publish"]
            del kwargs, snapshot, result

            current_raw = capture()
            current_notes = _note_revision(db)
            current = canonical_snapshot(apply_notes(db, current_raw), current_notes)
            del current_raw
            current["implementation_hash"] = implementation_fingerprint()
            if current["implementation_hash"] != implementation_hash:
                save("stale_formula", error_code="implementation_changed_before_publication", complete=False, published=False)
                return copy.deepcopy(state)
            if digest(financial_freshness_identity(current)) != financial_hash:
                save("stale_source", error_code="source_or_notes_changed_before_publication", complete=False, published=False)
                return copy.deepcopy(state)
            # Fresh computation also catches a changed engine implementation.
            current_result = calculate(current)
            if digest(_financial_result_identity(current_result)) != original_result_hash:
                save("stale_formula", error_code="formula_changed_before_publication", complete=False, published=False)
                return copy.deepcopy(state)
            if master_required:
                from app.services.unified_finance_parameters import persist_amounts
                amounts = getattr(adapter, "returned_amounts", None)
                if amounts is None:
                    raise ValueError("缺少飞书回传结果")
                sig = persist_amounts(db, batch, amounts)
                verification["feishu_amounts_hash"] = sig
                evidence = {**evidence, "feishu_amounts_hash": sig}
            from app.services.unified_finance_cases import reconcile_cases
            reconcile_cases(db,current,current_result,batch_id=batch.id,observed_at=_stamp())
            if not original_can_publish:
                batch.verification = {**batch.verification, **verification, "state": "financial_blocked"}
                batch.verified_at = datetime.now(timezone.utc)
                save("financial_blocked", complete=True, published=False)
                return copy.deepcopy(state)
            if not publish:
                batch.verification = {**batch.verification, **verification, "state": "verified_preview"}
                batch.verified_at = datetime.now(timezone.utc)
                save("verified_preview", complete=True, published=False)
                return copy.deepcopy(state)
            # Source identity is independently refreshed above, not supplied by
            # the external verifier. Store rechecks note version under its lock.
            evidence = {**evidence, "current_source_hash": source_hash,
                        "current_note_revision": current_notes}
            store.verify_and_publish(db, batch.id, evidence)
            save("published", complete=True, published=True)
            return copy.deepcopy(state)
        except Exception as exc:
            db.rollback()
            record = store.control(db, "run:" + run_key, lock=True)
            if record is None:
                record = UnifiedFinanceControl(key="run:" + run_key, revision=0, payload={})
                db.add(record)
            save("failed", error_code=_error_code(exc), error_type=type(exc).__name__, complete=False, published=False)
            if raise_on_error:
                raise
            return copy.deepcopy(state)


def run_daily_shadow(db: Session | None = None, *, source_db: Session | None = None,
                     adapter: ExternalAdapter | None = None,
                     as_of: str | None = None, year: int | None = None,
                     capture: Callable[[], dict] | None = None, publish: bool = False,
                     lock_path: str | Path | None = None) -> dict:
    """Scheduler target; caller decides activation, credentials and publication.

    No notification is sent. Same day/source/notes has one durable run; changed
    source receives a new run instead of replaying an older in-flight batch.
    """
    if db is None:
        from app.services.unified_finance_database import shadow_engine
        with Session(shadow_engine(), autoflush=False) as shadow_db:
            return run_daily_shadow(shadow_db, source_db=source_db, adapter=adapter,
                                    as_of=as_of, year=year, capture=capture,
                                    publish=publish, lock_path=lock_path)
    if capture is None and source_db is None:
        from app.database import SessionLocal
        def capture_new_transaction():
            with SessionLocal(autoflush=False) as source_session:
                try:
                    return build_snapshot(db=source_session, as_of=as_of, year=year)
                finally:
                    source_session.rollback()
        capture = capture_new_transaction
    as_of = as_of or datetime.now().astimezone().date().isoformat()
    year = year or int(as_of[:4])
    capture = capture or (lambda: build_snapshot(db=source_db, as_of=as_of, year=year))
    raw = capture()
    notes = _note_revision(db)
    canonical = canonical_snapshot(apply_notes(db, raw, persist=False), notes)
    canonical["implementation_hash"] = implementation_fingerprint()
    run_key = f"daily-{as_of}-{digest(canonical)[:16]}"
    del canonical
    first_snapshot = [raw]
    del raw

    def capture_once_then_refresh():
        if first_snapshot:
            return first_snapshot.pop()
        return capture()

    return run_shadow(db, capture=capture_once_then_refresh, adapter=adapter,
                      run_key=run_key, publish=publish, lock_path=lock_path)
