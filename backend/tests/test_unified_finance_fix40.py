"""Shadow audit: wrong-sign inputs, date scope, old aliases and exact cash proof."""
from copy import deepcopy
from types import SimpleNamespace
import pytest
from app.services.alipay_import import import_alipay_bill
from app.models.finance import AlipayFlow
from app.services import unified_finance_period_control as pc
from app.services.unified_finance_adapter import HUMAN_VIEWS, current_finance_columns
from app.services.unified_finance_cases import plan_cases
from tests.test_unified_finance_formula_extensions import calculation

HEADER='账务流水号,业务流水号,商品名称,发生时间,对方账号,收入金额,支出金额,账户余额,业务类型,备注\n'
ROW='L,T,"桌,椅",2026-12-05 20:50:01,merchant,125,0,200,交易付款,"备注,一"\n'


def test_quoted_name_newline_remark_retains_sign(db_session):
    value=HEADER+ROW.replace('备注,一','备注,\n一')
    assert import_alipay_bill(db_session,value,account='企业号').inserted==1
    record=db_session.query(AlipayFlow).one()
    assert (record.amount,record.balance,record.transaction_type)==(125,200,'交易付款')
    assert '桌,椅' in record.remark and '备注,\n一' in record.remark


@pytest.mark.parametrize('bad',['abc,0','20.001,0','125,15',',','NaN,0','Infinity,0','-1,0','0,xx','0,1.003'])
def test_corrupt_bill_never_partial_posts(db_session,bad):
    report=import_alipay_bill(db_session,HEADER+ROW+ROW.replace('125,0',bad),account='企业号')
    assert report.errors and report.skipped_invalid==1 and report.inserted==0
    assert not db_session.query(AlipayFlow).count()


@pytest.mark.parametrize('key',sorted(HUMAN_VIEWS))
def test_only_current_calculated_fields(key):
    calc=SimpleNamespace(actual_formula_name=lambda t,c: c+'__live')
    labels,amounts=HUMAN_VIEWS[key]
    fields={name:{} for name in labels|amounts|{'原预估','实际费用','利润分','原票金额','替换预估'}}
    for a in amounts:
        fields[a+'__old']={};fields[a+'__live']={}
    shown=current_finance_columns(calc,key,fields)
    assert shown==labels|{a+'__live' for a in amounts}
    fields.pop(next(iter(amounts))+'__live')
    with pytest.raises(ValueError,match='current_display_formula_missing'):
        current_finance_columns(calc,key,fields)


def test_profit_unknown_currency_and_bill_totals_are_distinct():
    calc=calculation()
    for key in ('calculation_03','calculation_04'):
        f=calc.formulas[key+':净利润']
        assert calc.ref(key,'利润已知') in f and '待核金额' in f and '/100' in f
    assert calc.ref('calculation_11','原票全额分') in calc.formulas['calculation_11:整票金额']
    assert calc.ref('calculation_11','账期金额分') in calc.formulas['calculation_11:本期分摊总额']


def credit(i=1):
    return dict(id=i,account='佳宝号',transaction_no='tx',transaction_type='转账',
                transaction_time='2026-02-01T08:00:00+08:00',balance='100.00',amount='100.00')


@pytest.mark.parametrize('conflict',['transaction_no','amount','balance','account','missing_decision','none'])
def test_control_mirrors_require_original_and_exact_decision(conflict):
    a=credit();b=dict(credit(2),transaction_time='2026-02-01T11:00:00+08:00',balance=None,transaction_type='转账红包')
    src={'tables':{'alipay_flows':[a,b]},'normalized':{'cash_events':[dict(pc._cash_projection(a,a['account']),source_id='alipay_flows:1')],
        'manual_decisions':[dict(decision='same_transfer_two_exports',excluded_source_id='alipay_flows:2',retained_source_id='alipay_flows:1')]}}
    if conflict=='missing_decision':src['normalized']['manual_decisions'].clear()
    elif conflict!='none':b[conflict]='99'
    checks=pc.capture_archive_controls(src,as_of='2026-02-28')['controls']
    assert sum(len(r['cash_ids'])for r in checks)==(1 if conflict=='none' else 2)
    assert any('raw_normalized_cash_scope_difference'in r['issues']for r in checks)==(conflict!='none')


def test_account_date_hold_instead_of_monthly_duplicates():
    src={'tables':{'alipay_flows':[dict(credit(),transaction_time=None)]},'normalized':{'cash_events':[]}}
    data=pc.capture_archive_controls(src,as_of='2026-12-14',months=['2026-01','2026-12'])
    assert data['undated_by_account']=={'佳宝号':['alipay_flows:1']}
    assert all(x['undated_account_hold']==1 and not x['ok'] and 'invalid_or_undated_erp_cash' not in x['issues']for x in data['controls'])


def proof():
    controls=dict(row_count=1,expense_cents=0,income_cents=10000)
    row=dict(transaction_no='tx',kind='转账',timestamp='2026-02-01T09:00:00+08:00',amount_cents=10000,balance_cents=20000)
    doc=dict(archive_id=77,sha256='a'*64,account='企业号',parser='automatic-alipay-v1',
             controls=dict(controls,coverage_start='2026-02-01',coverage_end='2026-02-02'),measured=controls,rows=[row])
    doc['evidence_hash']=pc.digest(doc)
    return doc


@pytest.mark.parametrize('conflict',['hash','date','balance','same','no_peer','different_account','valid'])
def test_shadow_recovery_rechecks_evidence_and_disappears_when_original_imported(conflict):
    a=dict(credit(),account='企业号')
    d=proof()
    if conflict=='hash':d['rows'][0]['amount_cents']+=1
    if conflict=='date':a['transaction_time']=d['rows'][0]['timestamp']
    if conflict=='balance':a['balance']='200'
    if conflict=='different_account':a['account']='主力号'
    if conflict=='same':a.update(balance='200',transaction_time=d['rows'][0]['timestamp'])
    rows=[] if conflict=='no_peer' else [a]
    recovered=pc.recover_statement_rows([d,deepcopy(d)],rows,'2026-02-01')
    assert len(recovered)==int(conflict=='valid')
    assert not pc.recover_statement_rows([d],rows+recovered,'2026-02-01')


def step(previous,batch,name='x',ver='one',day='2026-12-13',actual=0,err=False):
    src={'scope':{'cash_as_of':day},'as_of':day,'implementation_hash':ver,'formula_version':'F',
         'normalized':{'components':[{'id':'c1','name':name,'actual_cents':actual}]}}
    results={'datasets':{'exceptions':[{'id':'e','source_id':'c1','code':'missing'}] if err else []}}
    return plan_cases(previous,src,results,batch_id=batch,observed_at=day+'T15:00:00+08:00')


def test_day_rollover_and_code_only_update_do_not_drop_proof():
    before=step({},1,err=True)
    assert step(before,2,name='只改名称')['resolved_count']==0
    assert step(before,2,actual=0,ver='two')['resolved_count']==0
    after=step(before,2,actual=90,day='2026-12-14',ver='two')
    assert after['resolved_count']==1
    again=step(after,3,err=True,day='2026-12-14')
    assert 'resolution_batch_id' not in next(iter(again['cases'].values()))
