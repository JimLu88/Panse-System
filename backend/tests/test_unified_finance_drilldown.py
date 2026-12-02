"""Signed source drilldown on sealed synthetic archives, never a live reconciliation."""
from __future__ import annotations

import copy

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceRow
from app.services import unified_finance_store as store
from tests.test_unified_finance_api import PREFIX, workspace  # noqa: F401


def fixture_data():
    months = [
        {'id':'2025-12','month':'2025-12','gross_cents':3000,'refund_cents':0,'revenue_cents':3000,
         'order_cost_cents':0,'period_cost_cents':400,'rent_cents':400,'cost_cents':400,'profit_cents':2600},
        {'id':'2026-06','month':'2026-06','gross_cents':10000,'refund_cents':0,'revenue_cents':10000,
         'order_cost_cents':2500,'period_cost_cents':1000,'rent_cents':600,'cost_cents':3500,'profit_cents':6500},
        {'id':'2026-07','month':'2026-07','gross_cents':5000,'refund_cents':1200,'revenue_cents':3800,
         'order_cost_cents':800,'period_cost_cents':900,'rent_cents':600,'cost_cents':1700,'profit_cents':2100},
    ]
    orders = [{'id':'old','month':'2025-12','gross_cents':3000},
              {'id':'o1','month':'2026-06','gross_cents':10000},
              {'id':'o2','month':'2026-07','gross_cents':5000}]
    refunds = [{'id':'r1','month':'2026-07','order_id':'o1','amount_cents':1200,'evidence':'refund-original'}]
    def component(identity, month, order_id, category, cost, reserve=0, **extra):
        return {'id':identity,'month':month,'order_id':order_id,'category':category,
                'cost_cents':cost,'actual_cents':cost-reserve,'reserve_cents':reserve,**extra}
    components = [
        component('c1','2026-06','o1','parts',2500,500), component('c2','2026-07','o2','freight',800),
        component('rent-old','2025-12',None,'rent',400,fixed_source_id='rent2025'),
        component('rent-06','2026-06',None,'rent',600,fixed_source_id='rent2026'),
        component('rent-07','2026-07',None,'rent',600,fixed_source_id='rent2026'),
        component('software','2026-06',None,'ai_software',400),
        component('sample','2026-07',None,'sample',300),
    ]
    return {'months':months[1:],'historical_months':months,'orders':orders,'refunds':refunds,'components':components}


def seed(workspace, *, datasets=None, complete=True, inputs=True, version='drill-1', formula_inputs=None, formula_rows=None):
    data=copy.deepcopy(fixture_data() if datasets is None else datasets)
    normalized={key:copy.deepcopy(data[key]) for key in ('orders','refunds','components') if key in data} if inputs else {}
    if inputs:
        normalized['components']=[r for r in normalized.get('components',[]) if not r.get('fixed_source_id')]
        normalized['fixed_expenses']=[{'id':'rent2025','category':'rent','amount_cents':400,'evidence':'lease-old'},
                                      {'id':'rent2026','category':'rent','amount_cents':1200,'evidence':'lease-2026'}]
    snapshot={'as_of':'2026-12-03','source_version':version,'normalized':normalized}
    result={'formula_version':'drill-test-v1','can_publish':complete,'datasets':data,
            'totals':{'profit_cents':8600 if complete else None},
            'formula_inputs':formula_inputs or {},'formula_rows':formula_rows or []}
    result['input_hash']=store.digest(snapshot);result['result_hash']=store.digest(result)
    with Session(workspace.shadow) as db:
        batch=store.stage(db,snapshot,result);identity=batch.id;db.commit()
    return identity


def request(workspace, batch_id, metric='profit_cents', **params):
    return workspace.client.get(f'{PREFIX}/batches/{batch_id}/drilldown',
        params={'metric':metric,**params},headers=workspace.headers())


@pytest.mark.parametrize('metric,expected,count',[
    ('gross_cents',15000,2),('refund_cents',1200,1),('revenue_cents',13800,3),
    ('order_cost_cents',3300,2),('period_cost_cents',1900,4),('rent_cents',1200,2),
    ('cost_cents',5200,6),('profit_cents',8600,9),
])
def test_all_metrics_match_stored_signed_rows(workspace,metric,expected,count):
    batch=seed(workspace)
    response=request(workspace,batch,metric)
    assert response.status_code==200,response.text
    value=response.json()
    assert value['expected_cents']==value['detail_total_cents']==value['known_subtotal_cents']==expected
    assert value['matched'] is True and value['difference_cents']==0
    assert value['total']==count and sum(r['contribution_cents'] for r in value['rows'])==expected
    assert value['missing_datasets']==[] and value['missing_source_evidence_count']==0
    assert value['read_only'] and value['production_unchanged']


def test_refund_uses_its_own_month_and_cost_is_deducted_once(workspace):
    batch=seed(workspace)
    june=request(workspace,batch,scope='month',from_month='2026-06',to_month='2026-06').json()
    july=request(workspace,batch,scope='month',from_month='2026-07',to_month='2026-07').json()
    assert june['expected_cents']==6500 and not any(r['dataset']=='refunds' for r in june['rows'])
    refund=next(r for r in july['rows'] if r['dataset']=='refunds')
    assert refund['order_id']=='o1' and refund['contribution_cents']==-1200
    assert all(r['contribution_cents']==-r['amount_cents'] for r in july['rows'] if r['dataset']=='components')
    assert july['expected_cents']==2100 and july['matched']


def test_rent_is_subset_and_fixed_original_is_preserved(workspace):
    batch=seed(workspace)
    rent=request(workspace,batch,'rent_cents').json()
    costs=request(workspace,batch,'period_cost_cents').json()
    assert set(r['id'] for r in rent['rows']) < set(r['id'] for r in costs['rows'])
    assert rent['rows'][0]['evidence']['original_input']['evidence']=='lease-2026'
    assert all(r['scope']=='期间费用' and r['order_id'] is None for r in rent['rows'])


def test_pagination_keeps_full_totals_and_exact_order_without_tail_loss(workspace):
    batch=seed(workspace)
    pages=[request(workspace,batch,offset=i,limit=2).json() for i in range(0,10,2)]
    assert all(r['expected_cents']==r['detail_total_cents']==8600 and r['total']==9 for r in pages)
    identities=[r['id'] for p in pages for r in p['rows']]
    assert len(identities)==len(set(identities))==9
    assert request(workspace,batch,offset=10,limit=2).json()['rows']==[]


def test_previous_year_reads_same_batch_without_current_year_rows(workspace):
    batch=seed(workspace)
    old=request(workspace,batch,year=2025).json()
    assert old['batch_id']==batch and old['expected_cents']==old['detail_total_cents']==2600
    assert {r['month'] for r in old['rows']}=={'2025-12'}
    empty=request(workspace,batch,year=2024).json()
    assert empty['months']==[] and empty['expected_cents'] is None and empty['detail_total_cents'] is None
    assert not empty['matched']


def test_new_batch_does_not_rewrite_old_drilldown(workspace):
    old=seed(workspace)
    data=fixture_data();data['orders'][1]['gross_cents']=20000
    for rows in ('months','historical_months'):
        target=next(r for r in data[rows] if r['month']=='2026-06')
        for field in ('gross_cents','revenue_cents','profit_cents'):target[field]+=10000
    new=seed(workspace,datasets=data,version='new')
    assert request(workspace,old).json()['detail_total_cents']==8600
    assert request(workspace,new).json()['detail_total_cents']==18600


def test_formula_input_wins_over_previous_component_input(workspace):
    data=fixture_data()
    replaced={**data['components'][0],'inventory_coverage':{'receipt':'receipt-1','issue':'issue-1'}}
    coverage={'id':'c1:coverage:0:1','component_id':'c1','actual_cents':2000,'cost_cents':2500}
    batch=seed(workspace,formula_inputs={'components':[replaced]},formula_rows=[coverage])
    row=next(r for r in request(workspace,batch,'order_cost_cents').json()['rows'] if r['source_row_id']=='c1')
    assert row['evidence']['input_dataset']=='formula_input_components'
    assert row['evidence']['original_input']['inventory_coverage']['issue']=='issue-1'
    assert row['evidence']['coverage']==[coverage]
    assert row['actual_cents']==2000 and row['reserve_cents']==500 and row['amount_cents']==2500
    other=next(r for r in request(workspace,batch,'order_cost_cents').json()['rows'] if r['source_row_id']=='c2')
    assert other['source_evidence_available'] and other['evidence']['input_dataset']=='input_components'


def test_incomplete_legacy_alias_remains_unknown_in_period_but_not_single_month(workspace):
    data=fixture_data()
    for key in ('months','historical_months'):
        for row in data[key]:
            if 'profit_cents' in row:row['net_profit_cents']=row.pop('profit_cents')
    batch=seed(workspace,datasets=data,complete=False)
    assert request(workspace,batch).json()['expected_cents'] is None
    month=request(workspace,batch,scope='month',from_month='2026-06',to_month='2026-06').json()
    assert month['expected_cents']==6500 and month['matched']
    monthly=workspace.client.get(f'{PREFIX}/batches/{batch}/results',params={'table_key':'reports_monthly'},headers=workspace.headers()).json()
    assert monthly['totals']['profit_cents'] is None


def test_missing_summary_month_keeps_all_in_range_detail_and_never_claims_match(workspace):
    data=fixture_data()
    for key in ('months','historical_months'):
        data[key]=[r for r in data[key] if r['month']!='2026-07']
    batch=seed(workspace,datasets=data)
    result=request(workspace,batch,from_month='2026-06',to_month='2026-07').json()
    assert result['missing_summary_months']==['2026-07'] and result['detail_total_cents'] is None
    assert result['expected_cents']==6500 and result['known_subtotal_cents']==8600
    assert len(result['rows'])==9 and not result['matched']


def test_budget_origin_uses_explicit_formula_identity(workspace):
    data=fixture_data();data['components'][0]['id']='budget:promo:use:u1'
    coverage={'id':'cov-budget','component_id':'budget:promo:use:u1','budget_id':'promo','budget_use_id':'u1'}
    batch=seed(workspace,datasets=data,inputs=False,formula_inputs={'budgets':[{'id':'promo','evidence':'budget-original'}]},formula_rows=[coverage])
    row=next(r for r in request(workspace,batch,'order_cost_cents').json()['rows'] if r['source_row_id'].startswith('budget:'))
    assert row['source_evidence_available'] and row['evidence']['original_input']['evidence']=='budget-original'


@pytest.mark.parametrize('bad',[None,True,'2500',2.5])
def test_unknown_or_invalid_detail_amount_not_zero(workspace,bad):
    data=fixture_data();data['components'][0]['cost_cents']=bad
    batch=seed(workspace,datasets=data)
    result=request(workspace,batch,'order_cost_cents').json()
    assert result['unknown_amount_count']==1 and result['detail_total_cents'] is None
    assert result['known_subtotal_cents']==800 and result['difference_cents'] is None and not result['matched']


def test_missing_input_is_explicit_even_when_stored_amounts_match(workspace):
    batch=seed(workspace,inputs=False)
    result=request(workspace,batch).json()
    assert result['matched'] and result['missing_source_evidence_count']==9
    assert all(not r['source_evidence_available'] and r['evidence']['original_input'] is None for r in result['rows'])


def test_absent_dataset_is_not_treated_as_empty(workspace):
    data=fixture_data();del data['refunds']
    batch=seed(workspace,datasets=data)
    result=request(workspace,batch,'revenue_cents').json()
    assert result['missing_datasets']==['refunds'] and result['detail_total_cents'] is None
    assert result['known_subtotal_cents']==15000 and not result['matched']


def test_unknown_monthly_target_and_old_draft_scope_are_not_filled(workspace):
    batch=seed(workspace,complete=False)
    period=request(workspace,batch).json()
    month=request(workspace,batch,scope='month',from_month='2026-06',to_month='2026-06').json()
    assert period['expected_cents'] is None and not period['matched']
    assert month['expected_cents']==6500 and month['matched']
    data=fixture_data();data['historical_months'][1]['profit_cents']=None
    unknown=seed(workspace,datasets=data,complete=False,version='unknown-month')
    assert request(workspace,unknown).json()['expected_cents'] is None
    assert request(workspace,unknown,from_month='2026-07',to_month='2026-07').json()['expected_cents']==2100


def test_mismatched_stored_summary_preserves_difference_without_balance_row(workspace):
    data=fixture_data();data['historical_months'][1]['profit_cents']+=500
    batch=seed(workspace,datasets=data)
    result=request(workspace,batch).json()
    assert result['expected_cents']==9100 and result['detail_total_cents']==8600
    assert result['difference_cents']==-500 and not result['matched'] and len(result['rows'])==9


@pytest.mark.parametrize('params',[
    {'metric':'raw_sql'}, {'from_month':'2026-13'}, {'from_month':'2026-08','to_month':'2026-06'},
    {'year':2025,'from_month':'2026-01'}, {'scope':'month'}, {'scope':'month','from_month':'2026-06','to_month':'2026-07'},
    {'scope':'all'}, {'limit':201}, {'limit':0}, {'offset':-1}, {'year':1999},
])
def test_invalid_metric_range_and_paging_rejected(workspace,params):
    batch=seed(workspace)
    assert request(workspace,batch,**params).status_code==422


@pytest.mark.parametrize('user_id,expected',[(None,401),(2,403),(3,403),(4,403)])
def test_drilldown_requires_active_admin(workspace,user_id,expected):
    batch=seed(workspace)
    response=workspace.client.get(f'{PREFIX}/batches/{batch}/drilldown',params={'metric':'profit_cents'},
        headers=workspace.headers(user_id) if user_id else {})
    assert response.status_code==expected


@pytest.mark.parametrize('mutation',['payload','row_hash','delete','manifest'])
def test_changed_or_incomplete_archive_is_rejected(workspace,mutation):
    batch=seed(workspace)
    with Session(workspace.shadow) as db:
        row=db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id==batch,
            UnifiedFinanceRow.table_key=='components',UnifiedFinanceRow.row_id=='c1'))
        if mutation=='delete':db.delete(row)
        elif mutation=='manifest':
            obj=db.get(UnifiedFinanceBatch,batch);manifest=copy.deepcopy(obj.source_manifest)
            manifest['row_sets']['components']='tampered';obj.source_manifest=manifest
        else:
            row.payload={**row.payload,'cost_cents':1}
            if mutation=='row_hash':row.content_hash=store.digest(row.payload)
        db.commit()
    assert request(workspace,batch).status_code==409


def test_read_has_no_database_or_financial_write(workspace):
    batch=seed(workspace)
    statements=[]
    def guard(conn,cursor,statement,params,ctx,many):
        statements.append(statement)
        assert statement.lstrip().upper().startswith(('SELECT','PRAGMA')),statement
    event.listen(workspace.shadow,'before_cursor_execute',guard)
    try:
        assert request(workspace,batch).status_code==200
        assert request(workspace,99999).status_code==404
    finally:event.remove(workspace.shadow,'before_cursor_execute',guard)
    assert statements and workspace.auth_reads


@pytest.mark.parametrize('metadata',[
    {'凭证':'畔色费用😀','嵌套':{'后':None,'前':[True,False,'\n\t\\"']}},
    {'fraction':1.25,'negative_zero':-0.0,'exponent':1e-20,'large':9007199254740991},
    {'z':[{'b':2,'a':1},[],{}],'a':'same canonical key order'},
    {'unicode':'中文\u2028\u2029\x00尾'},
])
def test_row_hash_fast_path_matches_sealed_streaming_document_hash(workspace,metadata):
    data=fixture_data();data['components'][0]['source_metadata']=metadata
    # stage seals with the original streaming document encoder; the API must
    # verify exactly that hash despite using a bounded per-row encoding path.
    batch=seed(workspace,datasets=data)
    response=request(workspace,batch,'order_cost_cents')
    assert response.status_code==200 and response.json()['matched']
    row=next(r for r in response.json()['rows'] if r['source_row_id']=='c1')
    assert row['evidence']['stored_result']['source_metadata']==metadata
