import copy
import hashlib
import io

import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceControl, UnifiedFinanceRow
from app.services import unified_finance_period_control as pc
from app.services import unified_finance_store as store


ACCOUNT='主力号'
MONTH='2026-01'


def raw_statement(end='2026-01-31 23:59:59'):
    return ('支付宝交易记录明细查询\n'
        '起止时间:2026-01-01 00:00:00至'+end+'\n'
        '交易号,交易创建时间,类型,金额（元）,收/支\n'
        '10001,2026-01-02 12:00:00,交易分账,10.00,收入\n'
        '10002,2026-01-03 12:00:00,在线支付,3.00,支出\n'
        '共2笔\n已收入:10.00元\n已支出:3.00元\n期初余额:100.00元\n期末余额:107.00元\n').encode()


def document(body=None):
    body=body or raw_statement()
    return pc.auto_statement_evidence(body,filename='alipay_main_202601.csv',
        expected_sha256=hashlib.sha256(body).hexdigest(),account=ACCOUNT)


def cash_rows():
    return [dict(id=1,account=ACCOUNT,transaction_no='10001',transaction_time='2026-01-02T12:00:00+08:00',
        transaction_type='分账',amount='10.00',balance=None),
        dict(id=2,account=ACCOUNT,transaction_no='10002',transaction_time='2026-01-03T12:00:00+08:00',
        transaction_type='在线支付',amount='-3.00',balance=None)]


def check(docs=None,rows=None,**kwargs):
    return pc.reconcile_account_month(account=ACCOUNT,month=MONTH,documents=docs if docs is not None else [document()],
        cash_rows=rows if rows is not None else cash_rows(),**kwargs)


def test_real_cells_control_signs_and_exact_row_match():
    d=document();assert d['ok'],d
    result=check();assert result['ok'],result
    assert result['source_controls']['opening_cents']==10000
    assert result['source_controls']['closing_cents']==10700
    assert result['erp_controls']==dict(row_count=2,income_cents=1000,expense_cents=300)


@pytest.mark.parametrize('change,code',[
    (lambda b:b.replace(b'107.00',b'108.00'),'original_balance_not_closed'),
    (lambda b:b.replace('共2笔'.encode(),'共3笔'.encode()),'original_control_mismatch:row_count'),
    (lambda b:b.replace('已支出:3.00'.encode(),'已支出:4.00'.encode()),'original_control_mismatch:expense_cents'),
    (lambda b:b.replace('期初余额:100.00元'.encode(),b''),'missing_or_invalid_control:opening_cents')])
def test_missing_or_wrong_official_controls_never_use_derived_totals(change,code):
    d=document(change(raw_statement()));assert not d['ok'];assert code in d['issues']
    assert not check([d])['ok']


def test_archive_hash_and_evidence_tamper_are_rejected():
    with pytest.raises(ValueError,match='hash_mismatch'):
        pc.auto_statement_evidence(raw_statement(),filename='a.csv',expected_sha256='bad',account=ACCOUNT)
    d=document();d['rows'][0]['amount_cents']=2000
    assert 'statement_evidence_changed' in check([d])['issues']


@pytest.mark.parametrize('label,key',[
    ('已收入:10.00元','income_cents'),('已支出:3.00元','expense_cents'),('共2笔','row_count')])
def test_missing_control_is_not_a_second_conflicting_amount_alarm(label,key):
    d=document(raw_statement().replace(label.encode(),b''))
    assert 'missing_or_invalid_control:'+key in d['issues']
    assert 'original_control_mismatch:'+key not in d['issues']
    assert key not in d['controls']
    assert d['measured']==dict(row_count=2,income_cents=1000,expense_cents=300)
    assert not d['ok'] and not check([d])['ok']


def test_missing_extra_changed_duplicate_and_undated_cash_are_not_zero():
    assert not check(rows=cash_rows()[:1])['ok']
    rows=cash_rows();rows[0]['amount']='9.00';assert not check(rows=rows)['ok']
    rows=cash_rows();rows.append({**rows[0],'id':3});assert not check(rows=rows)['ok']
    rows=cash_rows();rows[0]['transaction_time']=None
    assert 'invalid_or_undated_erp_cash' in check(rows=rows)['issues']
    assert not check([])['ok']


def test_absent_original_is_not_reported_as_zero_or_mismatched_statement():
    result = check([])
    assert result['issues'] == ['full_month_original_statement_missing']
    assert not result['ok'] and not result['movements_verified']
    assert result['missing_rows'] is None and result['extra_rows'] is None
    assert result['erp_controls'] == dict(row_count=2, income_cents=1000, expense_cents=300)
    assert result['source_controls'] == {}
    # An authentic zero-row statement is different: these ERP entries conflict.
    empty = raw_statement().replace(b'10001,2026-01-02 12:00:00,' + '交易分账,10.00,收入\n'.encode(), b'')
    empty = empty.replace(b'10002,2026-01-03 12:00:00,' + '在线支付,3.00,支出\n'.encode(), b'')
    empty = empty.replace('共2笔'.encode(), '共0笔'.encode()).replace(b'10.00', b'0.00').replace(b'3.00', b'0.00').replace(b'107.00', b'100.00')
    actual_zero = check([document(empty)])
    assert actual_zero['extra_rows'] == 2
    assert 'erp_control_mismatch:row_count' in actual_zero['issues']


def test_reexport_dedup_and_conflicting_original_are_detected():
    assert check([document(),document()])['ok']
    body=raw_statement().replace(b'10001',b'99999')
    assert 'conflicting_full_month_statements' in check([document(),document(body)])['issues']


def test_current_month_incremental_scope_has_real_cutoff_and_cannot_claim_full_month():
    d=document(raw_statement('2026-01-10 17:22:00'))
    r=check([d],as_of='2026-01-10T17:22:00+08:00')
    assert r['ok'] and not r['full_month']
    assert r['as_of']=='2026-01-10T17:22:00+08:00'
    assert not check([d])['ok']


def test_timezone_equal_instant_is_same_cash_day():
    rows=cash_rows();rows[0]['transaction_time']='2026-01-02T04:00:00+00:00'
    assert check(rows=rows)['ok']


def test_enterprise_signed_expense_column_uses_business_id():
    body=('起始时间:2026-01-01 00:00:00\n结束时间:2026-01-31 23:59:59\n'
        '账务流水号,业务流水号,发生时间,收入金额(+元),支出金额(-元),账户余额(元),业务类型\n'
        '111,10001,2026-01-02 12:00:00,10.00,0.00,110.00,分账\n'
        '222,10002,2026-01-03 12:00:00,0.00,-3.00,107.00,在线支付\n'
        '共2笔\n收入合计:10.00元\n支出合计:3.00元\n期初余额:100.00元\n期末余额:107.00元').encode()
    d=document(body);assert d['ok'],d
    rows=cash_rows();rows[0]['balance']='110';rows[1]['balance']='107'
    assert check([d],rows)['ok']


def test_xlsx_auto_headers_and_missing_bank_balances_stay_pending():
    import openpyxl,csv
    wb=openpyxl.Workbook()
    for row in csv.reader(io.StringIO(raw_statement().decode())):wb.active.append(row)
    output=io.BytesIO();wb.save(output);content=output.getvalue()
    result=pc.auto_statement_evidence(content,filename='bill.xlsx',expected_sha256=hashlib.sha256(content).hexdigest(),account=ACCOUNT)
    assert result['ok'];assert result['sha256']==hashlib.sha256(content).hexdigest()
    d=document(raw_statement().replace('期末余额:107.00元'.encode(),b''))
    assert 'missing_or_invalid_control:closing_cents' in d['issues']


def test_server_archives_read_once_no_import_counters_as_proof():
    content=raw_statement();calls=[]
    source={'tables':{'imported_files':[{'id':7,'kind':'alipay','stored_path':'/safe/archive',
        'original_filename':'bill.csv','file_hash':hashlib.sha256(content).hexdigest(),
        'row_summary':{'account':ACCOUNT,'inserted':999}}],'alipay_flows':cash_rows()}}
    result=pc.capture_archive_controls(source,as_of='2026-01-31',read_archive=lambda p:(calls.append(p) or content))
    assert result['all_controls_verified'];assert calls==['/safe/archive']
    assert result['controls'][0]['source_controls']['row_count']==2
    source['tables']['imported_files'][0]['file_hash']='wrong'
    result=pc.capture_archive_controls(source,as_of='2026-01-31',read_archive=lambda p:content)
    assert not result['all_controls_verified'] and result['archive_issues']


def published(db,version,profit=700):
    normalized={'cash_events':[pc._cash_projection(r,ACCOUNT) for r in cash_rows()],
        'accounts':[{'id':'account:'+ACCOUNT}]}
    snapshot={'as_of':'2026-02-28','year':2026,'source_version':str(version),'note_revision':0,'normalized':normalized}
    month={'id':MONTH,'month':MONTH,'revenue_cents':1000,'order_cost_cents':100,
        'period_cost_cents':900-profit,'cost_cents':1000-profit,'profit_cents':profit}
    result={'formula_version':'test','can_publish':True,'totals':{'profit_cents':profit},'datasets':{'months':[month]}}
    result['input_hash']=store.digest(snapshot);result['result_hash']=store.digest(result)
    batch=store.stage(db,snapshot,result)
    contract={k:'h_'+k for k in ('formula_hash','input_set_hash','formula_set_hash','sealed_set_hash')}
    store.bind_external_contract(db,batch.id,contract)
    store.verify_and_publish(db,batch.id,{**contract,'source_hash':batch.source_manifest['fingerprint'],
        'result_set_hash':batch.result_hash,'state':'passed','difference_count':0})
    pc.record_account_controls(db,batch_id=batch.id,month=MONTH,controls=[check()],expected_accounts=[ACCOUNT])
    return batch


def args(batch,revision=0,request='close-1'):
    return dict(month=MONTH,batch_id=batch.id,expected_revision=revision,actor='operator',reason='真实月账核验',request_id=request)


def test_explicit_close_restate_preserves_original_and_never_double_adds_adjustment(finance_db_session):
    db=finance_db_session;first=published(db,1,700)
    assert pc.period_report(db,months=[MONTH])['totals']['profit_cents'] is None
    closed=pc.close_period(db,**args(first));db.commit()
    assert closed['original_batch_id']==first.id
    second=published(db,2,500)
    restated=pc.restate_period(db,**args(second,1,'restate-1'));db.commit()
    assert len(restated['events'])==2 and restated['events'][-1]['delta_cents']['profit_cents']==-200
    assert pc.period_report(db,months=[MONTH],view='original')['totals']['profit_cents']==700
    assert pc.period_report(db,months=[MONTH],view='restated')['totals']['profit_cents']==500


def test_replayed_request_is_idempotent_changed_request_and_revision_fail(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    first=pc.close_period(db,**args(batch));assert pc.close_period(db,**args(batch))==first
    with pytest.raises(ValueError,match='request_id_reused'):
        pc.close_period(db,**{**args(batch),'reason':'changed'})
    newer=published(db,2)
    with pytest.raises(ValueError,match='revision_conflict'):pc.restate_period(db,**args(newer,0,'new'))
    with pytest.raises(ValueError,match='newer_batch'):pc.restate_period(db,**args(batch,1,'new'))


def test_missing_controls_unknown_month_and_tampered_rows_block_close(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    with pytest.raises(ValueError,match='controls_missing'):
        pc.close_period(db,**{**args(batch),'month':'2026-02'})
    row=db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id==batch.id,UnifiedFinanceRow.table_key=='months'))
    row.payload={**row.payload,'profit_cents':701};db.flush()
    with pytest.raises(ValueError,match='tampered'):pc.close_period(db,**args(batch))


def test_missing_accounts_and_foreign_cash_receipt_cannot_be_bound(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    with pytest.raises(ValueError,match='account_scope'):pc.record_account_controls(db,batch_id=batch.id,month=MONTH,controls=[],expected_accounts=[])
    rows=cash_rows();rows[0]['id']=999
    receipt=check(rows=rows)
    with pytest.raises(ValueError,match='not_bound_to_batch'):pc.record_account_controls(db,batch_id=batch.id,month=MONTH,controls=[receipt],expected_accounts=[ACCOUNT])


def test_close_rollback_and_legacy_database_are_protected(finance_db_session,db_session):
    db=finance_db_session;batch=published(db,1);db.commit()
    pc.close_period(db,**args(batch));db.rollback()
    assert not db.get(UnifiedFinanceControl,'period:'+MONTH)
    with pytest.raises(ValueError,match='legacy_database'):pc.close_period(db_session,**args(batch))


def test_new_notes_after_verification_block_close(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    state=db.get(UnifiedFinanceControl,'publication');state.revision+=1;db.flush()
    with pytest.raises(ValueError,match='notes_changed'):pc.close_period(db,**args(batch))


def test_missing_report_month_is_unknown_and_duplicate_month_is_rejected(finance_db_session):
    db=finance_db_session;batch=published(db,1);pc.close_period(db,**args(batch))
    assert pc.period_report(db,months=[MONTH,'2026-02'])['totals']['profit_cents'] is None
    with pytest.raises(ValueError,match='duplicate'):pc.period_report(db,months=[MONTH,MONTH])


def test_missing_bank_boundary_still_reports_verified_movements_not_fake_extra_rows():
    d=document(raw_statement().replace('期初余额:100.00元'.encode(),b''))
    result=check([d])
    assert not result['ok'] and result['movements_verified']
    assert result['missing_rows']==result['extra_rows']==0
    assert 'missing_or_invalid_control:opening_cents' in result['issues']


def test_split_summary_cells_are_read_from_original_values():
    body=raw_statement().replace('已收入:10.00元'.encode(),'收入合计,10.00'.encode())
    assert document(body)['ok']


def test_xlsx_multiple_data_sheets_and_formulas_are_not_silently_selected():
    import openpyxl
    for variant in ('extra_sheet','formula'):
        wb=openpyxl.Workbook();wb.active.append(['data'])
        if variant=='extra_sheet':wb.create_sheet('second').append(['more'])
        else:wb.active.append(['=1+1'])
        out=io.BytesIO();wb.save(out);body=out.getvalue()
        with pytest.raises(ValueError,match='ambiguous|formula_valued'):
            pc.auto_statement_evidence(body,filename='a.xlsx',expected_sha256=hashlib.sha256(body).hexdigest(),account=ACCOUNT)


def test_control_tamper_partial_controls_and_closed_event_tamper_block(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    receipt=db.get(UnifiedFinanceControl,f'period-controls:{batch.id}:{MONTH}')
    proof=copy.deepcopy(receipt.payload);proof['controls'][ACCOUNT]['full_month']=False
    proof['receipt_hash']=pc.digest({k:v for k,v in proof.items() if k!='receipt_hash'})
    receipt.payload=proof;db.flush()
    with pytest.raises(ValueError,match='full_month_controls'):pc.close_period(db,**args(batch))
    proof['controls'][ACCOUNT]['full_month']=True
    proof['receipt_hash']=pc.digest({k:v for k,v in proof.items() if k!='receipt_hash'})
    receipt.payload=copy.deepcopy(proof);db.flush()
    pc.close_period(db,**args(batch))
    state=db.get(UnifiedFinanceControl,'period:'+MONTH);payload=copy.deepcopy(state.payload)
    payload['events'][0]['month_result']['profit_cents']=99999;state.payload=payload;db.flush()
    with pytest.raises(ValueError,match='closed_period_record_changed'):pc.period_report(db,months=[MONTH])


def test_two_concurrent_closes_have_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.models.unified_finance import ShadowFinanceBase
    engine=create_engine('sqlite:///'+str(tmp_path/'period.sqlite'),connect_args={'check_same_thread':False,'timeout':10})
    ShadowFinanceBase.metadata.create_all(engine)
    with Session(engine) as db:
        batch=published(db,1);bid=batch.id;db.commit()
    def close(request):
        with Session(engine,autoflush=False) as db:
            try:
                value=pc.close_period(db,month=MONTH,batch_id=bid,expected_revision=0,
                    actor='operator',reason='period',request_id=request)
                db.commit();return value['revision']
            except ValueError as exc:
                db.rollback();return str(exc)
    with ThreadPoolExecutor(2) as executor:results=list(executor.map(close,['first','second']))
    assert results.count(1)==1 and results.count('period_revision_conflict')==1
    with Session(engine) as db:assert len(db.get(UnifiedFinanceControl,'period:'+MONTH).payload['events'])==1
    engine.dispose()


def test_missing_non_alipay_accounts_have_blocked_rows_not_batch_failure():
    source={'tables':{'alipay_flows':cash_rows(),'account_balances':[{'account_name':'银行卡'}]},
        'normalized':{'accounts':[{'id':'account:余利宝'}]}}
    output=pc.capture_archive_controls(source,as_of='2026-01-31')
    assert output['expected_accounts']==sorted([ACCOUNT,'银行卡','余利宝'])
    assert len(output['controls'])==3 and all(not c['ok'] for c in output['controls'])
    assert all('full_month_original_statement_missing' in c['issues'] for c in output['controls'])


def test_pending_control_can_recover_preserving_both_receipts_and_readonly_status(finance_db_session):
    db=finance_db_session;batch=published(db,1)
    bad=check([])
    pc.record_account_controls(db,batch_id=batch.id,month=MONTH,controls=[bad],expected_accounts=[ACCOUNT])
    assert not pc.list_account_controls(db,batch.id)['all_verified']
    pc.record_account_controls(db,batch_id=batch.id,month=MONTH,controls=[check()],expected_accounts=[ACCOUNT])
    assert pc.list_account_controls(db,batch.id)['all_verified']
    proofs=db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like('period-proof:%'))).all()
    assert len(proofs)==2
    assert pc.get_period(db,MONTH)['status']=='open'
    assert pc.period_status(db)['periods']==[]
    assert db.get(UnifiedFinanceControl,'period:'+MONTH) is None
    pc.close_period(db,**args(batch))
    assert pc.period_status(db)['periods'][0]['original_batch_id']==batch.id
