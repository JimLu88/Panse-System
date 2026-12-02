import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceRow
from app.services import unified_finance_store as store


def stage(db,version='1',notes=0):
    snapshot={'as_of':'2026-12-02','source_version':version,'note_revision':notes,'normalized':{}}
    result={'formula_version':'v1','can_publish':True,'totals':{'profit_cents':100},
            'datasets':{'months':[{'id':'2026-01','month':'2026-01','profit_cents':100}],'orders':[]}}
    result['input_hash']=store.digest(snapshot)
    result['result_hash']=store.digest(result)
    return store.stage(db,snapshot,result)


def evidence(db,batch):
    contract={key:'expected_'+key for key in ('formula_hash','input_set_hash','formula_set_hash','sealed_set_hash')}
    store.bind_external_contract(db,batch.id,contract)
    return {**contract,'source_hash':batch.source_manifest['fingerprint'],'result_set_hash':batch.result_hash,
            'state':'passed','difference_count':0}


def test_staging_is_idempotent_and_does_not_publish(finance_db_session):
    batch=stage(finance_db_session)
    assert stage(finance_db_session).id==batch.id
    assert store.control(finance_db_session,'publication').payload=={}


def test_newer_version_cannot_be_replaced_by_late_old_version(finance_db_session):
    old=stage(finance_db_session,'1');new=stage(finance_db_session,'2')
    old_ev=evidence(finance_db_session,old);new_ev=evidence(finance_db_session,new)
    store.verify_and_publish(finance_db_session,new.id,new_ev)
    with pytest.raises(ValueError,match='late_batch'):
        store.verify_and_publish(finance_db_session,old.id,old_ev)


def test_arbitrary_nonempty_hashes_do_not_publish(finance_db_session):
    batch=stage(finance_db_session);ev=evidence(finance_db_session,batch);ev['formula_hash']='forged'
    with pytest.raises(ValueError,match='not_bound'):
        store.verify_and_publish(finance_db_session,batch.id,ev)


def test_row_removal_or_edit_blocks_publication(finance_db_session):
    batch=stage(finance_db_session);ev=evidence(finance_db_session,batch)
    row=finance_db_session.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id==batch.id))
    row.payload={**row.payload,'profit_cents':101};finance_db_session.flush()
    with pytest.raises(ValueError,match='tampered'):
        store.verify_and_publish(finance_db_session,batch.id,ev)


def test_full_row_set_verified_including_empty_tables(finance_db_session):
    batch=stage(finance_db_session);ev=evidence(finance_db_session,batch)
    batch_id=batch.id
    finance_db_session.commit();finance_db_session.expire_all()
    batch=finance_db_session.get(type(batch),batch_id)
    assert batch.source_manifest['row_sets']['months']
    store.verify_and_publish(finance_db_session,batch.id,ev)
    assert batch.status=='published'
    assert store.control(finance_db_session,'publication').payload['production_unchanged'] is True


def test_note_saved_during_calculation_cannot_be_marked_processed(finance_db_session):
    stage(finance_db_session)
    store.add_note(finance_db_session,table_key='components',row_id='c1',note='对应订单A',expected_revision=0,author='operator')
    with pytest.raises(ValueError,match='notes_changed_during'):
        stage(finance_db_session,'2',notes=0)


def test_note_conflict_preserves_first_writer_and_invalidates_batch(finance_db_session):
    batch=stage(finance_db_session);ev=evidence(finance_db_session,batch)
    store.add_note(finance_db_session,table_key='components',row_id='c1',note='AI费用',expected_revision=0,author='a')
    with pytest.raises(ValueError,match='note_conflict'):
        store.add_note(finance_db_session,table_key='components',row_id='c1',note='房租',expected_revision=0,author='b')
    assert store.latest_notes(finance_db_session,'components')['c1']['note']=='AI费用'
    with pytest.raises(ValueError,match='notes_changed'):
        store.verify_and_publish(finance_db_session,batch.id,ev)
