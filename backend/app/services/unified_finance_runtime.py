"""Daily parallel-finance runner: old DB read-only, one new ledger, no messages."""
from __future__ import annotations

import copy
import json
import os
import re
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceRow
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_database import shadow_engine, state_directory
from app.services.unified_finance_pipeline import (
    PipelineBusy, _writer_lock, run_daily_shadow, canonical_snapshot,
    implementation_fingerprint, inventory_business_identity,
)
from app.services.unified_finance_source import build_snapshot
from app.services import unified_finance_store as store


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def read_activation(root):
    path = Path(root) / 'activation.json'
    if not path.is_file():
        return {'enabled': False}
    config = json.loads(path.read_text(encoding='utf-8'))
    if config.get('tenant') != 'panse' or config.get('mode') != 'shadow':
        raise ValueError('finance_activation_tenant_or_mode_mismatch')
    if config.get('legacy_switch') is not False:
        raise ValueError('finance_legacy_switch_forbidden')
    return config


def capture_live(*, as_of, year, session_factory=None,fixed_cost_rules=None,
                 financial_history_start_year=None,date_evidence=None,product_lineage_evidence=None,cash_direction_evidence=None,income_settings=None):
    # A new transaction for every capture: rereading one REPEATABLE READ
    # transaction would conceal financial changes made during remote syncing.
    if session_factory is None:
        from app.database import SessionLocal
        session_factory = SessionLocal
    with session_factory(autoflush=False) as source:
        try:
            return build_snapshot(db=source, as_of=as_of, year=year,
                fixed_cost_rules=fixed_cost_rules,financial_history_start_year=financial_history_start_year,
                date_evidence=date_evidence,product_lineage_evidence=product_lineage_evidence,
                cash_direction_evidence=cash_direction_evidence,income_settings=income_settings)
        finally:
            source.rollback()


def historical_control_months(snapshot,as_of):
    """Include empty months between the earliest known history and the cutoff."""
    cutoff=date.fromisoformat(as_of).strftime('%Y-%m')
    months=set()
    def add(value):
        if isinstance(value,str) and re.fullmatch(r'\d{4}-\d{2}(?:-\d{2}.*)?',value):
            try:
                month=date.fromisoformat(value[:7]+'-01').strftime('%Y-%m')
            except ValueError:
                return
            if month<=cutoff:months.add(month)
    for value in snapshot.get('months',[]):add(value)
    for name in ('orders','refunds','components','fixed_expenses','cash_events','gaps'):
        for row in snapshot.get('normalized',{}).get(name,[]):
            for key in ('month','date','start_month','active_from_month'):add(row.get(key))
    first=min(months) if months else cutoff
    year,month=map(int,first.split('-'));result=[]
    while f'{year:04d}-{month:02d}'<=cutoff:
        result.append(f'{year:04d}-{month:02d}')
        year,month=(year+1,1) if month==12 else (year,month+1)
    return result


def attach_capture_evidence(snapshot,*,root,as_of,allow_policy_creation=True):
    """Called under the bootstrap writer lock, after the read-only DB capture.

    Missing archives remain account-control failures. They are not translated
    to successful zero balances, and never prevent other facts being displayed.
    """
    from app.services.unified_finance_inventory import derive_policy, POLICY_SCHEMA, EVIDENCE_SCHEMA
    from app.services.unified_finance_period_control import capture_archive_controls
    root=Path(root);policy_path=root/'inventory-policy.json'
    create_policy=not policy_path.is_file()
    if policy_path.is_file():
        policy=json.loads(policy_path.read_text(encoding='utf-8'))
    else:
        if not allow_policy_creation:
            raise ValueError('inventory_policy_file_missing_during_run')
        policy=derive_policy(snapshot)
    if (not isinstance(policy,dict) or policy.get('schema')!=POLICY_SCHEMA
            or policy.get('locked') is not True or not policy.get('version')
            or not isinstance(policy.get('groups'),list)):
        raise ValueError('inventory_policy_contract_invalid')
    if create_policy:
        write_json(policy_path,policy)
    evidence_path=root/'inventory-evidence.json'
    evidence=json.loads(evidence_path.read_text(encoding='utf-8')) if evidence_path.is_file() else {'schema':EVIDENCE_SCHEMA}
    if not isinstance(evidence,dict) or evidence.get('schema')!=EVIDENCE_SCHEMA:
        raise ValueError('inventory_evidence_contract_invalid')
    result=dict(snapshot)
    result['inventory_policy']=policy
    result['inventory_evidence']=evidence
    additions=[]
    result['account_control_evidence']=capture_archive_controls(result,as_of=as_of,
        months=historical_control_months(result,as_of),supplemental_events=additions)
    if additions:
        normalized=dict(snapshot['normalized'])
        normalized['cash_events']=[*normalized['cash_events'],*additions]
        from app.services.unified_finance_classification import rule_rows
        normalized['classification_rules']=rule_rows(normalized['cash_events'])
        normalized['source_coverage']=[dict(row,statement_recovery_count=len(additions),
            normalized_count=len(normalized['cash_events'])) if row.get('id')=='cash_events' else row
            for row in normalized.get('source_coverage',[])]
        result['normalized']=normalized
    return result


def _read_only_credentials(db):
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))


def previous_inventory_context(db):
    """Read one verified immutable predecessor before this run stages anything."""
    from app.services.unified_finance_inventory import SCHEMA
    for batch in db.scalars(select(UnifiedFinanceBatch).order_by(UnifiedFinanceBatch.id.desc())):
        verification = batch.verification or {}
        verified = verification.get('state') in ('verified_preview', 'financial_blocked') or (
            batch.status == 'published' and verification.get('state') == 'passed')
        row_sets = batch.source_manifest.get('row_sets', {})
        if not verified or verification.get('difference_count') != 0 or 'inventory_state' not in row_sets:
            continue
        if (batch.result_hash != store.digest(row_sets)
                or verification.get('result_set_hash') != batch.result_hash):
            raise ValueError('previous_inventory_batch_hash_invalid')
        records = list(db.scalars(select(UnifiedFinanceRow).where(
            UnifiedFinanceRow.batch_id == batch.id, UnifiedFinanceRow.table_key == 'inventory_state')))
        if len(records) != 1:
            raise ValueError('previous_inventory_state_missing_or_duplicate')
        row = records[0]
        if (store.digest(row.payload) != row.content_hash
                or store.digest([(row.row_id, row.content_hash)]) != row_sets['inventory_state']):
            raise ValueError('previous_inventory_state_hash_invalid')
        value = row.payload.get('value')
        if (not isinstance(value, dict) or value.get('schema') != SCHEMA
                or value.get('result_hash') != store.digest({k: v for k, v in value.items() if k != 'result_hash'})):
            raise ValueError('previous_inventory_result_invalid')
        baseline = store.control(db, f'inventory-baseline:{batch.id}')
        proof = copy.deepcopy(baseline.payload) if baseline is not None else None
        if proof is not None and (proof.get('batch_id') != batch.id
                or proof.get('source_fingerprint') != batch.source_manifest['fingerprint']
                or proof.get('receipt_hash') != store.digest({k: v for k, v in proof.items() if k != 'receipt_hash'})):
            raise ValueError('previous_inventory_baseline_invalid')
        return {'batch_id': batch.id, 'state': copy.deepcopy(value), 'baseline': proof}
    return None


def reporting_year(as_of,year=None,*,force=False):
    current=int(as_of[:4])
    if year is not None and (not force or type(year) is not int or not 2000<=year<=current):
        raise ValueError('historical_report_year_requires_explicit_maintenance_run')
    return year if year is not None else current


def synchronize(*, root=None, as_of=None,year=None,source_factory=None, shadow_factory=None,
                capture=None, force=False, adapter_class=UnifiedFinanceFeishuAdapter):
    """One bounded run, resume via durable workspaces; never activates old reports.

``force`` is the explicit maintenance entrypoint, not a bypass of lock or tenant
configuration. Ordinary scheduler calls need the verified activation receipt.
"""
    root = Path(root) if root else state_directory()
    config = read_activation(root)
    if not config.get('enabled') and not force:
        return {'state': 'disabled', 'mode': 'shadow', 'production_unchanged': True}
    if not config.get('tenant'):
        raise ValueError('finance_tenant_activation_required')
    as_of = as_of or datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    # A setup-year hint must never freeze a daily schedule in an old year.
    year = reporting_year(as_of,year,force=force)
    if source_factory is None:
        from app.database import SessionLocal
        source_factory = SessionLocal
    shadow_factory = shadow_factory or (lambda **kwargs: Session(shadow_engine(), **kwargs))
    with _writer_lock(root/'bootstrap.lock'):
        from app.services.unified_finance_checkpoint import CheckpointStore
        bootstrap_path = root/'bootstrap.json'
        checkpoint_store = CheckpointStore(bootstrap_path)
        if not checkpoint_store.exists():
            raise ValueError('verified_feishu_workspace_binding_required')
        workspace = checkpoint_store.load()
        # A binding is intentionally provisioned. No auto-discovery of another
        # tenant's table, no use of legacy generic Feishu sync configuration.
        if not workspace.get('bases') or not workspace.get('tables'):
            raise ValueError('verified_feishu_workspace_empty')
        rules_path=root/'fixed-cost-rules.json'
        fixed_rules=json.loads(rules_path.read_text(encoding='utf-8')) if rules_path.is_file() else None
        history_start=int(config.get('financial_history_start_year')
            or (fixed_rules or {}).get('history_start_year') or config.get('year') or year)
        if not 2000<=history_start<=int(as_of[:4]):
            raise ValueError('invalid_financial_history_start_year')
        with shadow_factory(autoflush=False) as db, source_factory(autoflush=False) as credentials, ExitStack() as cleanup:
            _read_only_credentials(credentials)
            def persist(value, *, dirty_table=None):
                return checkpoint_store.save(value, dirty_table=dirty_table)
            def bind(bindings):
                row = store.control(db, 'feishu_bindings', lock=True)
                if row is None:
                    row = UnifiedFinanceControl(key='feishu_bindings', revision=0, payload={})
                    db.add(row)
                row.payload = {**row.payload,**copy.deepcopy(bindings)}
                row.revision += 1
                db.commit()
            adapter = adapter_class(credentials, persistent_state=workspace,
                persist_state=persist, archive_root=root, binding_callback=bind, partitioned_checkpoint=True,
                incremental_working_set=True,read_concurrency=3)
            if callable(getattr(adapter, 'close', None)):
                cleanup.callback(adapter.close)
            # Pull only the one user-editable note column before capturing a new
            # batch. Conflicts stay explicit; notes never write the legacy DB.
            from app.services.unified_finance_notes import pull_feishu_notes
            last_id = workspace.get('last_result_batch_id')
            notes_receipt = {'state': 'no_previous_results'}
            if last_id and db.get(UnifiedFinanceBatch, int(last_id)):
                client = adapter.client({}, lambda value: None)
                notes_receipt = pull_feishu_notes(db, client, batch_id=int(last_id), remote_batch_id=last_id,
                    records_reader=client.notes_records)
                db.commit()
            # Freeze the predecessor once. Final freshness must not accidentally
            # compare against the new staged result or another later pointer.
            inventory_context = previous_inventory_context(db)
            inventory_previous = None
            inventory_basis_selected = False
            inventory_initialized=(root/'inventory-policy.json').is_file()
            captures = []
            def live_capture():
                nonlocal fixed_rules,inventory_initialized
                if rules_path.is_file() and fixed_rules is not None and json.loads(rules_path.read_text(encoding='utf-8'))!=fixed_rules:
                    raise ValueError('fixed_cost_rules_file_changed_during_run')
                date_path=root/'cash-date-evidence.json'
                date_evidence=json.loads(date_path.read_text(encoding='utf-8')) if date_path.is_file() else None
                product_path=root/'product-price-lineage-evidence.json'
                product_evidence=json.loads(product_path.read_text(encoding='utf-8')) if product_path.is_file() else None
                direction_path=root/'cash-direction-evidence.json'
                direction_evidence=json.loads(direction_path.read_text(encoding='utf-8')) if direction_path.is_file() else None
                income_settings = None
                if "parameter_master" in config or "cost_controls" in config or config.get("income_table_id"):
                    from app.services.unified_finance_cost_policy import read_parameters, digest as parameter_digest
                    policy_client = adapter.client({},lambda value:None)
                    try:
                        income_settings = read_parameters(policy_client, config)
                        if income_settings is not None:
                            captures.append(parameter_digest(income_settings))
                    finally:
                        policy_client.close()
                snapshot=capture_live(as_of=as_of,year=year,session_factory=source_factory,
                    fixed_cost_rules=fixed_rules,financial_history_start_year=history_start,date_evidence=date_evidence,
                    product_lineage_evidence=product_evidence,cash_direction_evidence=direction_evidence,income_settings=income_settings)
                supplied=snapshot.get('fixed_cost_rules')
                if supplied is not None:
                    if fixed_rules is not None and supplied!=fixed_rules:
                        raise ValueError('fixed_cost_rule_version_changed_during_capture')
                    if fixed_rules is None:
                        write_json(rules_path,supplied)
                        fixed_rules=copy.deepcopy(supplied)
                        if not config.get('financial_history_start_year'):
                            config['financial_history_start_year']=history_start
                            write_json(root/'activation.json',config)
                snapshot=attach_capture_evidence(snapshot,root=root,as_of=as_of,
                    allow_policy_creation=not inventory_initialized)
                inventory_initialized=True
                return snapshot
            raw_capture = capture or live_capture
            def source_capture():
                nonlocal notes_receipt, inventory_previous, inventory_basis_selected
                # On the final freshness capture, also observe edits made while
                # Feishu was calculating. The pipeline reads note_revision next.
                current_id=getattr(adapter,'prepared_batch_id',None)
                if current_id and db.get(UnifiedFinanceBatch,int(current_id)):
                    client=adapter.client({},lambda value:None)
                    notes_receipt=pull_feishu_notes(db,client,batch_id=int(current_id),remote_batch_id=current_id,
                        records_reader=client.notes_records)
                    db.commit()
                snapshot = dict(raw_capture())
                if not inventory_basis_selected:
                    if inventory_context is not None:
                        from app.services.unified_finance_notes import apply_notes
                        publication = store.control(db, 'publication')
                        revision = publication.revision if publication is not None else 0
                        current = canonical_snapshot(apply_notes(db, snapshot, persist=False), revision)
                        current['implementation_hash'] = implementation_fingerprint()
                        baseline = inventory_context['baseline']
                        # Reuse only saved inputs from the last verified batch.
                        # Old batches without this proof migrate once using their
                        # actual stored result; never infer a missing old basis.
                        if baseline is not None and baseline['business_input_hash'] == inventory_business_identity(current):
                            inventory_previous = copy.deepcopy(baseline['inventory_previous'])
                        else:
                            inventory_previous = copy.deepcopy(inventory_context['state'])
                    inventory_basis_selected = True
                if inventory_previous is not None:
                    snapshot['inventory_previous'] = copy.deepcopy(inventory_previous)
                else:
                    snapshot.pop('inventory_previous', None)
                return snapshot
            receipt = run_daily_shadow(db, capture=source_capture, adapter=adapter,
                as_of=as_of,year=year,publish=True,lock_path=root/'pipeline.lock')
            if receipt.get('state') in ('published','verified_preview','financial_blocked','stale_source','stale_formula','verification_failed','failed'):
                adapter.finalize_status(receipt)
            if receipt.get('state') in ('published','verified_preview','financial_blocked'):
                if hasattr(adapter,'finalize_verified_navigation'):
                    adapter.finalize_verified_navigation(receipt)
                from app.services.unified_finance_cases import list_cases
                if hasattr(adapter,'finalize_cases'):
                    adapter.finalize_cases(receipt,list_cases(db,receipt['batch_id']))
                workspace['last_result_batch_id'] = receipt['batch_id']
                persist(workspace)
                batch=db.get(UnifiedFinanceBatch,receipt['batch_id'])
                verified=store.control(db,'note_verification',lock=True)
                if verified is None:
                    verified=UnifiedFinanceControl(key='note_verification',revision=0,payload={})
                    db.add(verified)
                if batch.note_revision>=verified.revision:
                    verified.revision=batch.note_revision
                    verified.payload={'batch_id':batch.id,'state':receipt['state'],
                        **({'parameter_hash':captures[0]} if captures else {})}
                db.commit()
                # The human input column has no conditional-write API. Never
                # overwrite it; ERP annotations are projected as result text.
            credentials.rollback()
            summary = {k:receipt.get(k) for k in ('run_key','state','batch_id','cutoff','complete',
                'published','exception_count','blocking_count','error_code','error_type','updated_at')}
            summary.update(mode='shadow',production_unchanged=True,notes=notes_receipt)
            try:
                summary['checkpoint_cleanup'] = checkpoint_store.compact(
                    verified=receipt.get('state') in ('published','verified_preview','financial_blocked'))
            except Exception as exc:
                code = str(exc).split(':', 1)[0]
                if '://' in str(exc) or not re.fullmatch(r'[A-Za-z0-9_ -]{1,120}', code):
                    code = type(exc).__name__
                summary['checkpoint_cleanup'] = {'state': 'failed', 'error_code': code,
                    'error_type': type(exc).__name__}
            write_json(root/'latest-run.json',summary)
            return summary


def parameter_change(client, config, verified):
    """Compare the effective settings to the last batch, never to the last poll."""
    from app.services.unified_finance_cost_policy import read_parameters, digest
    settings = read_parameters(client, config)
    saved = (verified.payload or {}).get("parameter_hash") if verified else None
    return (digest(settings) if settings is not None else None) != saved


def poll_feishu_notes_job(_legacy_session=None):
    """Watch notes and financial parameters on the same existing queue."""
    root=state_directory()
    try:
        config=read_activation(root)
        if not config.get('enabled'):
            return {'state':'disabled','_run_status':'skipped','skipped':'disabled'}
        with _writer_lock(root/'bootstrap.lock'):
            from app.services.unified_finance_checkpoint import CheckpointStore
            path=root/'bootstrap.json'
            checkpoint_store=CheckpointStore(path)
            if not checkpoint_store.exists():
                return {'state':'not_initialized','_run_status':'skipped','skipped':'not_initialized'}
            workspace=checkpoint_store.load_note_index()
            batch_id=workspace.get('last_result_batch_id')
            if not batch_id:
                return {'state':'awaiting_first_result','_run_status':'skipped','skipped':'awaiting_first_result'}
            from app.database import SessionLocal
            from app.services.unified_finance_notes import pull_feishu_notes
            from app.services.unified_finance_feishu import ShadowFeishu
            with Session(shadow_engine(),autoflush=False) as db,SessionLocal(autoflush=False) as credentials, ExitStack() as cleanup:
                _read_only_credentials(credentials)
                if not db.get(UnifiedFinanceBatch,int(batch_id)):
                    raise ValueError('notes_poll_original_batch_missing')
                prior=store.control(db,'publication');revision=prior.revision if prior else 0
                client=ShadowFeishu(credentials,workspace,lambda value:None)
                if callable(getattr(client, 'close', None)):
                    cleanup.callback(client.close)
                receipt=pull_feishu_notes(db,client,batch_id=int(batch_id),remote_batch_id=batch_id,
                    records_reader=client.notes_records)
                after=store.control(db,'publication');changed=bool(after and after.revision!=revision)
                verified=store.control(db,'note_verification')
                parameters_changed=parameter_change(client,config,verified)
                needs_compute=bool(after and after.revision>(verified.revision if verified else 0))
                db.commit();credentials.rollback()
            from app.services.unified_finance_triggers import mark_dirty,status as queue_status
            queue=queue_status(root=root)
            queued=False
            if changed or ((parameters_changed or needs_compute) and (not queue.get('pending') or queue.get('state')=='queue_unavailable')):
                enqueue=mark_dirty('financial_settings' if parameters_changed else 'feishu_notes_changed',root=root)
                if enqueue.get('state') not in ('queued','spooled'):
                    raise ValueError('finance_note_enqueue_not_persisted')
                queued=True
            result={'state':'queued' if queued else 'unchanged','notes':receipt,'changed':changed or parameters_changed,'parameters_changed':parameters_changed,
                'observed_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()}
            write_json(root/'latest-note-poll.json',result)
            return result
    except PipelineBusy:
        return {'state':'already_running','_run_status':'skipped','skipped':'already_running'}
    except Exception as exc:
        code=str(exc).split(':',1)[0]
        if not re.fullmatch(r'[A-Za-z0-9_ -]{1,120}',code):code=type(exc).__name__
        result={'state':'failed','error_code':code,'_run_status':'fail','_error':code,
            'observed_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()}
        write_json(root/'latest-note-poll.json',result)
        return result


def scheduled_job(_legacy_session=None):
    """Scheduler signature; the passed legacy write session is never used."""
    try:
        result=synchronize()
        if result.get('state') in ('failed','verification_failed'):
            result={**result,'_run_status':'fail','_error':result.get('error_code') or result['state']}
        elif result.get('state') in ('disabled','already_running','stale_source','stale_formula'):
            result={**result,'_run_status':'skipped','skipped':result['state']}
        return result
    except PipelineBusy:
        return {'state':'already_running','mode':'shadow','production_unchanged':True,'_run_status':'skipped','skipped':'already_running'}
    except Exception as exc:
        code = str(exc).split(':',1)[0]
        if '://' in str(exc) or not re.fullmatch(r'[A-Za-z0-9_ -]{1,120}',code):
            code=type(exc).__name__
        result={'state':'failed','error_code':code,'mode':'shadow','production_unchanged':True,'_run_status':'fail','_error':code,
                'observed_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()}
        # No exception bubbles into generic external alerting. The exact
        # structured failure remains in the local/ERP runtime status.
        write_json(state_directory()/'latest-run.json',result)
        return result


if __name__ == '__main__':
    print(json.dumps(synchronize(force=True),ensure_ascii=False))
