"""Append-only shadow results, optimistic notes and monotonic publication.

No function in this module mutates business data or points legacy reports at
shadow results. Publishing means publishing *within the parallel workspace*.
"""
from __future__ import annotations

import hashlib
import json
import copy
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceNote, UnifiedFinanceRow


_STAGE_FLUSH_ROWS = 500


def digest(value) -> str:
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest(value)


def control(db: Session, key: str, *, lock=False):
    query = select(UnifiedFinanceControl).where(UnifiedFinanceControl.key == key)
    return db.scalar(query.with_for_update() if lock else query)


def _publication_write(db: Session, *, increment=False):
    """Acquire a real database writer lock, including on SQLite.

    SELECT FOR UPDATE is ignored by SQLite. An UPDATE holds its write lock
    until the caller commits/rolls back, so note revision reads cannot race.
    The atomic increment never writes an ORM-cached old revision back.
    """
    dialect = db.get_bind().dialect.name
    if dialect == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
    elif dialect == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        raise ValueError('unsupported_shadow_database_lock')
    db.execute(insert(UnifiedFinanceControl).values(key='publication', revision=0, payload={})
        .on_conflict_do_nothing(index_elements=['key']))
    statement = update(UnifiedFinanceControl).where(UnifiedFinanceControl.key == 'publication').values(
        revision=UnifiedFinanceControl.revision + (1 if increment else 0)).returning(UnifiedFinanceControl)
    return db.scalars(statement, execution_options={'populate_existing': True}).one()


def bump_note_revision(db: Session) -> int:
    """Invalidate pending calculations atomically; caller owns the transaction."""
    return _publication_write(db, increment=True).revision


def stage(db: Session, snapshot: dict, result: dict) -> UnifiedFinanceBatch:
    """Stage bounded row batches; caller commits or rolls back the one transaction.

    Flush releases pending ORM objects, but never commits a partial result or
    publishes it. Any error still requires the caller's transaction rollback.
    """
    input_hash = digest(snapshot)
    if result.get('input_hash')!=input_hash:
        raise ValueError('calculation_input_mismatch')
    if result.get('result_hash')!=digest({k:v for k,v in result.items() if k!='result_hash'}):
        raise ValueError('calculation_result_tampered')
    state = control(db, 'publication', lock=True)
    if state is None:
        state = UnifiedFinanceControl(key='publication', revision=0, payload={})
        db.add(state)
        db.flush()
    note_revision = state.revision
    if snapshot.get('note_revision',0)!=note_revision:
        raise ValueError('notes_changed_during_calculation')
    identity = {'source': snapshot.get('fingerprint') or input_hash,
                'formula': result.get('formula_version') or result.get('engine_formula_version') or 'unified-v1',
                'engine':result.get('engine_formula_version'),'calculation_hash':result['result_hash'],'notes': note_revision}
    fingerprint = digest(identity)
    previous = db.scalar(select(UnifiedFinanceBatch).where(UnifiedFinanceBatch.fingerprint == fingerprint))
    if previous:
        return previous
    report_months = snapshot.get('months') or []
    report_year = snapshot.get('year') or (str(report_months[0])[:4] if report_months else str(snapshot['as_of'])[:4])
    manifest = {'fingerprint': identity['source'], 'source_version':snapshot.get('source_version','unknown'),
                'report_year':int(report_year),
                'source_dates':snapshot.get('source_dates',{}), 'counts':{}, 'row_sets':{},
                'mode':'shadow','notes_revision':note_revision,
                'source_status':{},'totals':result.get('totals',{}),'scope':copy.deepcopy(result.get('scope',{})),
                'complete':result.get('totals',{}).get('profit_cents') is not None}
    if 'master_controls' in snapshot.get('normalized',{}):
        manifest['requires_feishu_amounts'] = True
        if 'cash_bridge' in result.get('datasets',{}):
            manifest['feishu_cash_contract'] = 1
    batch = UnifiedFinanceBatch(fingerprint=fingerprint, status='draft', cutoff=str(snapshot['as_of']),
        source_version=str(snapshot.get('source_version','unknown'))[:128], formula_version=identity['formula'],
        note_revision=note_revision, source_manifest=copy.deepcopy(manifest),
        verification={'state':'awaiting_feishu','difference_count':None,'engine_can_publish':result.get('can_publish',False)})
    db.add(batch)
    db.flush()
    datasets = dict(result.get('datasets', {}))
    datasets['formula_rows']=result.get('formula_rows',[])
    for key, values in result.get('formula_inputs',{}).items():
        if isinstance(values,list):
            datasets['formula_input_'+key]=values
    # Keep formula inputs separate from expected results. These are never profit.
    for key, values in snapshot.get('normalized', {}).items():
        if isinstance(values,list):
            datasets['input_'+key]=values
    for key, values in snapshot.get('source_datasets', {}).items():
        name=key if key.startswith('source__') else 'source__'+key
        if isinstance(values,dict):
            manifest['source_status'][name]={k:v for k,v in values.items() if k!='rows'}
            datasets[name]=values.get('rows',[])
        else:
            datasets[name]=values
    pending_rows = 0
    for table_key, values in datasets.items():
        seen=set(); rows=[]
        for index, value in enumerate(values):
            row=dict(value)
            row_id=str(row.get('id',row.get('month',row.get('account_id', index))))
            if row_id in seen:
                raise ValueError(f'duplicate_result_identity:{table_key}:{row_id}')
            seen.add(row_id)
            content_hash = digest(row)
            rows.append((row_id,content_hash))
            db.add(UnifiedFinanceRow(batch_id=batch.id,table_key=table_key,row_id=row_id,content_hash=content_hash,payload=row))
            pending_rows += 1
            if pending_rows >= _STAGE_FLUSH_ROWS:
                db.flush()
                pending_rows = 0
        manifest['counts'][table_key]=len(rows)
        manifest['row_sets'][table_key]=digest(sorted(rows))
    batch.source_manifest=copy.deepcopy(manifest)
    batch.result_hash=digest(manifest['row_sets'])
    db.flush()
    return batch


def verify_and_publish(db: Session, batch_id: int, evidence: dict) -> UnifiedFinanceBatch:
    """Publish a sealed shadow batch only after full-set, input, and formula verification."""
    state = control(db,'publication',lock=True)
    batch = db.get(UnifiedFinanceBatch,batch_id)
    if not state or not batch:
        raise ValueError('batch_not_found')
    if batch.status == 'published':
        return batch
    if state.revision != batch.note_revision:
        raise ValueError('notes_changed_recalculate')
    if int(state.payload.get('batch_id',0)) >= batch.id:
        raise ValueError('late_batch_cannot_replace_newer')
    required = ('source_hash','formula_hash','input_set_hash','formula_set_hash','result_set_hash','sealed_set_hash')
    if any(not evidence.get(k) for k in required):
        raise ValueError('incomplete_verification_evidence')
    if evidence['source_hash'] != batch.source_manifest['fingerprint']:
        raise ValueError('source_changed')
    if evidence['result_set_hash'] != batch.result_hash:
        raise ValueError('result_set_changed')
    contract=batch.source_manifest.get('external_contract')
    if not contract or any(evidence.get(k)!=contract.get(k) for k in ('formula_hash','input_set_hash','formula_set_hash','sealed_set_hash')):
        raise ValueError('external_verification_not_bound_to_batch')
    if evidence.get('difference_count') != 0 or evidence.get('state') != 'passed':
        raise ValueError('formula_verification_failed')
    if not batch.verification.get('engine_can_publish'):
        raise ValueError('financial_validation_failed')
    rows=db.scalars(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id==batch.id)).all()
    sets={}
    for row in rows:
        if digest(row.payload)!=row.content_hash:
            raise ValueError('stored_result_tampered')
        sets.setdefault(row.table_key,[]).append((row.row_id,row.content_hash))
    actual={k:digest(sorted(v)) for k,v in sets.items()}
    expected=batch.source_manifest['row_sets']
    # Empty datasets intentionally contain no physical rows.
    for k in expected:
        actual.setdefault(k,digest([]))
    if actual!=expected:
        raise ValueError('stored_row_set_incomplete')
    previous_payload=copy.deepcopy(state.payload)
    next_payload={'batch_id':batch.id,'previous_batch_id':previous_payload.get('batch_id'),
                  'mode':'shadow','production_unchanged':True}
    # The version check and pointer switch are one SQL write. This also
    # serializes with note edits, which take the same database write lock.
    claimed=db.scalar(update(UnifiedFinanceControl).where(
        UnifiedFinanceControl.key=='publication',
        UnifiedFinanceControl.revision==batch.note_revision,
        UnifiedFinanceControl.payload==previous_payload).values(payload=next_payload)
        .returning(UnifiedFinanceControl.key), execution_options={'synchronize_session':False})
    if claimed is None:
        raise ValueError('publication_changed_recalculate')
    db.expire(state,['payload','revision'])
    batch.verification=dict(evidence)
    batch.status='published'
    batch.verified_at=datetime.now(timezone.utc)
    db.flush()
    return batch


def bind_external_contract(db:Session,batch_id:int,contract:dict):
    """Freeze independently derived expected manifests before external writing."""
    batch=db.get(UnifiedFinanceBatch,batch_id)
    if not batch or batch.status!='draft':
        raise ValueError('batch_not_draft')
    required=('formula_hash','input_set_hash','formula_set_hash','sealed_set_hash')
    if any(not contract.get(k) for k in required):
        raise ValueError('external_contract_incomplete')
    previous=batch.source_manifest.get('external_contract')
    if previous and previous!=contract:
        raise ValueError('external_contract_changed')
    batch.source_manifest={**batch.source_manifest,'external_contract':dict(contract)}
    db.flush()


def add_note(db: Session, *, table_key: str, row_id: str, note: str, expected_revision: int,
             author: str, origin='erp', force_revision=False) -> UnifiedFinanceNote:
    _publication_write(db)
    latest=db.scalar(select(UnifiedFinanceNote).where(UnifiedFinanceNote.table_key==table_key,
        UnifiedFinanceNote.row_id==row_id).order_by(UnifiedFinanceNote.revision.desc()).limit(1))
    revision=latest.revision if latest else 0
    if expected_revision!=revision:
        raise ValueError('note_conflict_reload')
    if latest and latest.note==note and not force_revision:
        return latest
    row=UnifiedFinanceNote(table_key=table_key,row_id=row_id,revision=revision+1,
        note=note,origin=origin,author=author)
    db.add(row)
    bump_note_revision(db)
    db.flush()
    return row


def latest_notes(db: Session, table_key: str) -> dict:
    rows=db.scalars(select(UnifiedFinanceNote).where(UnifiedFinanceNote.table_key==table_key)
        .order_by(UnifiedFinanceNote.revision)).all()
    return {r.row_id:{'note':r.note,'row_version':r.revision} for r in rows}
