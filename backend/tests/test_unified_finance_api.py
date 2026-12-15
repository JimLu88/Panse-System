"""Exercise the real router and auth guards against two isolated SQLite stores.

No app.main import, scheduler, external service, production connection, or role
guard override. Only the legacy DB provider and shadow engine are substituted.
"""
from __future__ import annotations

import copy
import gzip
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import unified_finance as api
from app.database import get_db as legacy_get_db
from app.models.auth import User
from app.models.unified_finance import (
    ShadowFinanceBase, UnifiedFinanceBatch, UnifiedFinanceControl,
    UnifiedFinanceNote, UnifiedFinanceRow,
)
from app.services import auth_service, unified_finance_database, unified_finance_store as store


PREFIX = '/api/unified-finance'
MONTHS = [
    {'id': '2026-06', 'month': '2026-06', 'revenue_cents': 10000,
     'order_cost_cents': 4000, 'period_cost_cents': 500, 'profit_cents': 5500},
    {'id': '2026-07', 'month': '2026-07', 'revenue_cents': 20000,
     'order_cost_cents': 7000, 'period_cost_cents': 1000, 'profit_cents': 12000},
    {'id': '2026-08', 'month': '2026-08', 'revenue_cents': 30000,
     'order_cost_cents': 11000, 'period_cost_cents': 1500, 'profit_cents': 17500},
]


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    shadow = create_engine(f"sqlite:///{(tmp_path / 'shadow.sqlite').as_posix()}",
                           connect_args={'check_same_thread': False})
    users = create_engine('sqlite://', connect_args={'check_same_thread': False},
                          poolclass=StaticPool)
    ShadowFinanceBase.metadata.create_all(shadow)
    User.__table__.create(users)
    roles = [('admin', True), ('operator', True), ('viewer', True), ('admin', False)]
    with Session(users) as db:
        db.add_all([User(id=i, username=f'user-{i}', password_hash='unused-test-only',
                         role=role, is_active=active)
                    for i, (role, active) in enumerate(roles, 1)])
        db.commit()

    auth_reads = []

    @event.listens_for(users, 'before_cursor_execute')
    def forbid_legacy_write(connection, cursor, statement, parameters, context, many):
        assert statement.lstrip().upper().startswith(('SELECT', 'PRAGMA')), statement
        auth_reads.append(statement)

    def user_db():
        with Session(users) as db:
            yield db

    # Keep get_shadow_db itself and both require_role('admin') closures real.
    monkeypatch.setattr(unified_finance_database, 'shadow_engine', lambda: shadow)
    from app.services import unified_finance_triggers
    monkeypatch.setattr(unified_finance_triggers,'state_directory',lambda:tmp_path/'trigger-state')
    monkeypatch.setattr(auth_service, '_jwt_secret_cache', 'unified-finance-local-test-only')
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[legacy_get_db] = user_db
    tokens = {i: auth_service.create_token(user_id=i, username=f'user-{i}', role=role)
              for i, (role, _) in enumerate(roles, 1)}

    def headers(user_id=1):
        return {'Authorization': f'Bearer {tokens[user_id]}'}

    def seed(*, datasets=None, source_datasets=None, complete=True, version='test-1'):
        snapshot = {'as_of': '2026-12-03', 'source_version': version,
                    'normalized': {}, 'source_dates': {'cash': '2026-12-02'},
                    'source_datasets': copy.deepcopy(source_datasets or {})}
        with Session(shadow) as db:
            state = store.control(db, 'publication')
            snapshot['note_revision'] = state.revision if state else 0
            result = {'formula_version': 'test-v1', 'can_publish': complete,
                      'datasets': copy.deepcopy(datasets or {'months': MONTHS}),
                      'totals': {'profit_cents': 35000 if complete else None}}
            result['input_hash'] = store.digest(snapshot)
            result['result_hash'] = store.digest(result)
            batch = store.stage(db, snapshot, result)
            batch_id = batch.id
            db.commit()
        return batch_id

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, shadow=shadow, users=users,
                              headers=headers, seed=seed, auth_reads=auth_reads)
    app.dependency_overrides.clear()
    shadow.dispose()
    users.dispose()


def get_result(workspace, batch_id, key='reports_monthly', **params):
    return workspace.client.get(f'{PREFIX}/batches/{batch_id}/results',
        params={'table_key': key, **params}, headers=workspace.headers())


@pytest.mark.parametrize('has_document', [True, False])
def test_statistics_real_engine_stage_and_results_share_feishu_evidence(workspace, has_document):
    from tests.test_unified_finance_engine import snapshot
    from tests.test_unified_finance_transaction_statistics import parse
    from app.services.unified_finance_engine import calculate
    from app.services.unified_finance_directory import foundation_rows
    source=snapshot()
    source['account_control_evidence']={'controls':[], 'documents':[parse()] if has_document else []}
    original=copy.deepcopy(source)
    calculated=calculate(source)
    with Session(workspace.shadow) as db:
        batch=store.stage(db,source,calculated); bid=batch.id; db.commit()
    response=get_result(workspace,bid,'control_08').json()
    assert response['status']=='draft'
    assert response['total']==int(has_document)
    assert response['dataset']=='transaction_statistics'
    assert response['totals']=={} and source==original
    if has_document:
        row=response['rows'][0]
        feishu=foundation_rows(source,calculated,bid)['control_08'][0]
        assert row['treatment']==feishu['处理结果']
        assert row['original_controls']['expense_cents']==row['recomputed_controls']['expense_cents']==4000
        assert not row['cash_verified'] and 'amount_cents' not in row
    else:
        assert response['rows']==[]


def test_classification_filters_apply_to_whole_dataset_before_pagination(workspace):
    batch = workspace.seed(datasets={'cash_treatment': [
        {'id': 'first', 'category': '配件', 'date': '2026-06-01', 'needs_review': True},
        {'id': 'second', 'category': '房租', 'date': '2026-07-01', 'needs_review': True},
        {'id': 'third', 'category': '配件', 'date': '2026-07-01', 'needs_review': False},
        {'id': 'fourth', 'category': '配件', 'date': '2026-07-01', 'needs_review': True}]})
    response = get_result(workspace, batch, 'foundation_02', category='配件', review_only=True,
                          from_month='2026-07', to_month='2026-07', limit=1)
    assert response.status_code == 200
    assert response.json()['total'] == 1
    assert response.json()['rows'][0]['id'] == 'fourth'


def test_period_reads_explain_missing_controls_without_creating_closed_month(workspace):
    batch_id=workspace.seed()
    response=workspace.client.get(f'{PREFIX}/periods/2026-06',params={'batch_id':batch_id},headers=workspace.headers())
    assert response.status_code==200
    data=response.json()
    assert data['status']=='open' and data['revision']==0 and not data['readiness']['can_close']
    assert data['readiness']['reasons'][0]['code']=='verified_published_batch_required'
    assert workspace.client.get(f'{PREFIX}/periods',headers=workspace.headers()).json()['periods']==[]
    assert workspace.client.get(f'{PREFIX}/batches/{batch_id}/account-controls',headers=workspace.headers()).json()['all_verified'] is False
    report=workspace.client.get(f'{PREFIX}/periods/report',params={'from_month':'2026-06','to_month':'2026-07'},headers=workspace.headers())
    assert report.status_code==200 and report.json()['totals']['profit_cents'] is None
    assert report.json()['missing_months']==['2026-06','2026-07']


def test_period_explicit_actions_auth_revision_and_original_restated_report(workspace):
    from tests.test_unified_finance_period_control import published
    with Session(workspace.shadow) as db:
        first=published(db,1,700);first_id=first.id;db.commit()
    payload={'batch_id':first_id,'expected_revision':0,'reason':'完成原件核对','request_id':'api-close-1'}
    url=f'{PREFIX}/periods/2026-01/close'
    assert workspace.client.post(url,json=payload,headers=workspace.headers(2)).status_code==403
    response=workspace.client.post(url,json=payload,headers=workspace.headers())
    assert response.status_code==200,response.text
    assert response.json()['events'][0]['actor']=='user-1'
    assert workspace.client.post(url,json=payload,headers=workspace.headers()).json()==response.json()
    with Session(workspace.shadow) as db:
        newer=published(db,2,500);new_id=newer.id;db.commit()
    restate={**payload,'batch_id':new_id,'request_id':'api-restate-1'}
    url=f'{PREFIX}/periods/2026-01/restate'
    assert workspace.client.post(url,json=restate,headers=workspace.headers()).status_code==409
    restate['expected_revision']=1
    assert workspace.client.post(url,json=restate,headers=workspace.headers()).status_code==200
    for view,profit in [('original',700),('restated',500)]:
        report=workspace.client.get(f'{PREFIX}/periods/report',params={'from_month':'2026-01','to_month':'2026-01','view':view},headers=workspace.headers()).json()
        assert report['totals']['profit_cents']==profit and not report['delta_added_again']


def test_pending_financial_change_blocks_new_close_but_keeps_successful_retry_idempotent(workspace,monkeypatch):
    from tests.test_unified_finance_period_control import published
    from app.services import unified_finance_triggers as triggers
    with Session(workspace.shadow) as db:
        batch=published(db,1);batch_id=batch.id;db.commit()
    payload={'batch_id':batch_id,'expected_revision':0,'reason':'完成核对','request_id':'queue-close'}
    url=f'{PREFIX}/periods/2026-01/close'
    monkeypatch.setattr(triggers,'status',lambda:{'pending':True})
    assert workspace.client.post(url,json=payload,headers=workspace.headers()).status_code==409
    monkeypatch.setattr(triggers,'status',lambda:{'pending':False})
    first=workspace.client.post(url,json=payload,headers=workspace.headers())
    assert first.status_code==200
    monkeypatch.setattr(triggers,'status',lambda:{'pending':True})
    retry=workspace.client.post(url,json=payload,headers=workspace.headers())
    assert retry.status_code==200 and retry.json()==first.json()


@pytest.mark.parametrize('params',[{'from_month':'2026-13','to_month':'2026-13'},
    {'from_month':'2026-02','to_month':'2026-01'},{'from_month':'2026-01','to_month':'2040-01'},
    {'from_month':'2026-01','to_month':'2026-01','view':'combined'}])
def test_period_report_rejects_invalid_or_double_counted_view(workspace,params):
    assert workspace.client.get(f'{PREFIX}/periods/report',params=params,headers=workspace.headers()).status_code==422


def test_latest_batch_recalculates_previous_year_without_mixing_year_totals(workspace):
    previous={'id':'2025-12','month':'2025-12','revenue_cents':9000,
              'order_cost_cents':5000,'period_cost_cents':1000,'profit_cents':3000}
    batch_id=workspace.seed(datasets={'months':MONTHS,'historical_months':[previous,*MONTHS]})
    current=get_result(workspace,batch_id).json()
    old=get_result(workspace,batch_id,year=2025).json()
    assert current['selected_year']==2026 and current['totals']['profit_cents']==35000
    assert current['available_years']==[2025,2026]
    assert old['total']==1 and old['totals']['profit_cents']==3000
    assert old['rows'][0]['month']=='2025-12' and old['dataset']=='months'
    assert get_result(workspace,batch_id,year=2025,from_month='2026-01').status_code==422


def test_monthly_unknown_in_other_year_does_not_blank_selected_complete_year(workspace):
    previous={'id':'2025-12','month':'2025-12','revenue_cents':None,
              'order_cost_cents':5000,'period_cost_cents':1000,'profit_cents':None}
    batch_id=workspace.seed(datasets={'months':MONTHS,'historical_months':[previous,*MONTHS]},complete=False)
    assert get_result(workspace,batch_id).json()['totals']['profit_cents']==35000
    assert get_result(workspace,batch_id,year=2025).json()['totals']['profit_cents'] is None


def test_empty_status_and_catalog_do_not_create_business_tables(workspace):
    status = workspace.client.get(f'{PREFIX}/status', headers=workspace.headers())
    assert status.status_code == 200
    payload=status.json()
    assert payload.pop('recalculation')=={'state':'idle','pending':False,'revision':0,'completed_revision':0,
                                        'last_run_state':None,'last_batch_id':None,'error_code':None}
    assert payload == {'mode': 'shadow', 'production_unchanged': True,
                            'active_version_id': None, 'latest_batch': None, 'reviewed_batch': None,
                                'pending_notes_count': 0, 'attention_notes_count': 0,
                                'note_revision':0,'processed_note_revision':0,'catalog_revision':0}
    catalog = workspace.client.get(f'{PREFIX}/catalog', headers=workspace.headers()).json()
    assert catalog['result_table_count'] == len(catalog['tables']) == 149
    assert len(catalog['support_tables']) == 66
    assert any(r['table_key']=='control_08' and r['read_only'] for r in catalog['support_tables'])
    assert next(t for t in catalog['support_tables'] if t['table_key']=='control_06')['read_only']
    assert all(not x.get('feishu_url') for x in catalog['tables'])
    assert set(inspect(workspace.shadow).get_table_names()) == set(ShadowFinanceBase.metadata.tables)
    assert inspect(workspace.users).get_table_names() == ['users']


def test_parsed_notes_stay_pending_until_external_verification(workspace):
    workspace.seed()
    with Session(workspace.shadow) as db:
        state=db.get(UnifiedFinanceControl,'publication');state.revision=2
        db.add(UnifiedFinanceControl(key='note_processing',revision=2,payload={'attention_count':0}))
        db.commit()
    result=workspace.client.get(f'{PREFIX}/status',headers=workspace.headers()).json()
    assert result['pending_notes_count']==2 and result['processed_note_revision']==0
    assert workspace.auth_reads


def test_status_lists_latest_and_active_batches_separately(workspace):
    old = workspace.seed()
    latest = workspace.seed(version='test-2')
    with Session(workspace.shadow) as db:
        state = db.get(UnifiedFinanceControl, 'publication')
        state.revision = 3
        state.payload = {'batch_id': old, 'processed_note_revision': 1}
        db.add(UnifiedFinanceControl(key='note_processing', revision=1, payload={'attention_count': 2}))
        db.add(UnifiedFinanceControl(key='note_verification', revision=1, payload={'batch_id':old}))
        db.commit()
    status = workspace.client.get(f'{PREFIX}/status', headers=workspace.headers()).json()
    assert status['latest_batch']['id'] == latest
    assert status['active_version_id'] == old
    assert status['pending_notes_count'] == 2
    assert status['attention_notes_count'] == 2
    batches = workspace.client.get(f'{PREFIX}/batches', params={'limit': 1},
                                    headers=workspace.headers()).json()['batches']
    assert [b['id'] for b in batches] == [latest]


def test_month_filter_uses_whole_filtered_set_for_totals_not_visible_page(workspace):
    batch = workspace.seed()
    response = get_result(workspace, batch, from_month='2026-07', to_month='2026-08', limit=1)
    assert response.status_code == 200
    data = response.json()
    assert data['total'] == 2 and len(data['rows']) == 1
    assert data['rows'][0]['month'] == '2026-07'
    assert data['totals'] == {'revenue_cents': 50000, 'order_cost_cents': 18000,
                              'period_cost_cents': 2500, 'profit_cents': 29500}
    assert data['source_dates'] == {'cash': '2026-12-02'}
    assert data['overall_incomplete'] is False


@pytest.mark.parametrize('bad_value', [None, '12000', True, 12000.25])
def test_unknown_or_noninteger_amount_is_not_zero_or_partial_total(workspace, bad_value):
    rows = copy.deepcopy(MONTHS)
    rows[1]['profit_cents'] = bad_value
    batch = workspace.seed(datasets={'months': rows})
    data = get_result(workspace, batch).json()
    assert data['totals']['profit_cents'] is None
    assert data['totals']['revenue_cents'] == 60000


def test_incomplete_capture_distinguishes_known_subtotals_from_complete_profit(workspace):
    batch = workspace.seed(complete=False)
    data = get_result(workspace, batch).json()
    assert data['overall_incomplete'] is True
    assert data['totals']['profit_cents'] is None
    assert data['totals']['revenue_cents'] is None
    assert data['totals']['cost_cents'] is None
    assert data['known_subtotals']['profit_cents'] == 35000
    assert data['known_subtotals']['revenue_cents'] == 60000


def test_unknown_other_month_does_not_blank_known_selected_operating_total(workspace):
    rows=copy.deepcopy(MONTHS)
    rows[0]['profit_cents']=None
    rows[0]['order_cost_cents']=None
    batch=workspace.seed(datasets={'months':rows},complete=False)
    selected=get_result(workspace,batch,from_month='2026-07',to_month='2026-08').json()
    assert selected['totals']['profit_cents']==29500
    assert selected['totals']['revenue_cents']==50000
    assert selected['overall_incomplete'] is True
    whole=get_result(workspace,batch).json()
    assert whole['totals']['profit_cents'] is None
    assert whole['totals']['revenue_cents']==60000


def test_pagination_is_stable_and_does_not_skip_tail(workspace):
    rows = [{'id': f'fee-{i}', 'date': '2026-07-01', 'amount_cents': i} for i in range(27)]
    batch = workspace.seed(datasets={'components': rows})
    first = get_result(workspace, batch, 'expenses', limit=25).json()
    tail = get_result(workspace, batch, 'expenses', offset=25, limit=25).json()
    assert first['total'] == tail['total'] == 27
    assert [r['id'] for r in first['rows'] + tail['rows']] == [r['id'] for r in rows]
    assert get_result(workspace, batch, 'expenses', offset=27).json()['rows'] == []


def test_raw_source_preserves_status_and_money_without_calling_it_profit(workspace):
    source = {'source__logistics_bills': {'status': 'connected',
        'financial_status': 'source_only', 'message': '原始账单来源',
        'rows': [{'id': 'freight-7', 'date': '2026-07-01', 'amount_cents': 12345}]}}
    batch = workspace.seed(source_datasets=source)
    data = get_result(workspace, batch, 'logistics_bills__bills').json()
    assert data['status'] == 'connected'
    assert data['financial_status'] == 'source_only'
    assert data['message'] == '原始账单来源'
    assert data['rows'][0]['amount_cents'] == 12345
    assert data['totals'] == {}


def test_unconnected_source_and_connected_empty_source_are_distinct(workspace):
    absent = workspace.seed()
    empty = workspace.seed(version='empty', source_datasets={'source__logistics_bills': {
        'status': 'connected_empty', 'financial_status': 'source_only', 'rows': [],
        'message': '本批来源没有记录'}})
    missing = get_result(workspace, absent, 'logistics_bills__bills').json()
    connected = get_result(workspace, empty, 'logistics_bills__bills').json()
    assert missing['status'] == 'source_not_connected'
    assert connected['status'] == 'connected_empty'
    assert missing['rows'] == connected['rows'] == []
    assert missing['totals'] == connected['totals'] == {}


def test_real_empty_purchase_snapshot_remains_connected_in_results(workspace):
    from tests.test_unified_finance_purchase_evidence import raw_purchase
    from app.services.unified_finance_source import build_snapshot
    from app.services.unified_finance_engine import calculate
    raw = raw_purchase()
    raw['tables']['purchase_cost_links'] = []
    raw['purchase_cost_evidence'] = []
    snapshot = build_snapshot(source=raw)
    with Session(workspace.shadow) as db:
        batch = store.stage(db, snapshot, calculate(snapshot))
        batch_id = batch.id
        db.commit()
    response = get_result(workspace, batch_id, 'calculation_11')
    assert response.status_code == 200
    assert response.json()['status'] == 'draft'
    assert response.json()['rows'] == []
    assert response.json()['total'] == 0


def test_real_catalog_source_envelopes_keep_all_paginated_rows_and_status(workspace):
    from app.services.unified_finance_source_catalog import build_catalog_sources
    source = build_catalog_sources(snapshot={'source_version': 'catalog-actual', 'as_of': '2026-12-03',
        'tables': {'prepay_ledgers': [{'id': i, 'amount': None if i == 26 else '12.34',
                    'category': 'aftersales', 'order_no': f'O{i}'} for i in range(1, 28)],
                   'recon_snapshots': [], 'delivery_notes': [{'id': 1, 'total_amount': '12.34'}],
                   'delivery_note_lines': [{'id': 1, 'delivery_note_id': 1, 'amount': '12.34'}]}})
    batch = workspace.seed(source_datasets=source)
    first = get_result(workspace, batch, 'recon_center__prepay', limit=25).json()
    tail = get_result(workspace, batch, 'recon_center__prepay', offset=25, limit=25).json()
    assert first['status'] == 'connected' and first['total'] == tail['total'] == 27
    rows = first['rows'] + tail['rows']
    assert [row['id'] for row in rows] == [f'prepay_ledgers:{i}' for i in range(1, 28)]
    assert rows[-2]['amount_cents'] is None
    assert first['totals'] == {} and tail['totals'] == {}
    historical = get_result(workspace, batch, 'reconciliation__ledger_check').json()
    assert historical['status'] == 'connected_empty'
    assert historical['financial_status'] == 'historical_reconciliation_only'
    assert '不代表0差异' in historical['message']
    deliveries = get_result(workspace, batch, 'route_suppliers').json()
    assert {row['id'] for row in deliveries['rows']} == {'delivery_notes:1', 'delivery_note_lines:1'}


def test_catalog_missing_table_is_visible_through_api_as_missing(workspace):
    from app.services.unified_finance_source_catalog import build_catalog_sources
    source = build_catalog_sources(snapshot={'source_version': 'catalog-missing', 'as_of': '2026-12-03', 'tables': {}})
    batch = workspace.seed(source_datasets=source)
    response = get_result(workspace, batch, 'recon_center__prepay')
    assert response.status_code == 200
    data = response.json()
    assert data['status'] == 'source_missing' and data['rows'] == []
    assert 'prepay_ledgers' in data['message'] and data['totals'] == {}


def test_notes_roundtrip_conflict_and_idempotence_leave_stored_amounts_unchanged(workspace):
    batch = workspace.seed(datasets={'components': [{'id': 'fee-1', 'amount_cents': 12345}]})
    payload = {'batch_id': batch, 'table_key': 'expenses', 'row_id': 'fee-1',
               'note': '这是7月软件费用', 'expected_row_version': 0}
    saved = workspace.client.post(f'{PREFIX}/notes', json=payload, headers=workspace.headers())
    assert saved.status_code == 200 and saved.json()['row_version'] == 1
    conflict = workspace.client.post(f'{PREFIX}/notes',
        json={**payload, 'note': '过期客户端的修改'}, headers=workspace.headers())
    assert conflict.status_code == 409
    repeated = workspace.client.post(f'{PREFIX}/notes',
        json={**payload, 'expected_row_version': 1}, headers=workspace.headers())
    assert repeated.status_code == 200 and repeated.json()['note_id'] == saved.json()['note_id']
    row = get_result(workspace, batch, 'expenses').json()['rows'][0]
    assert (row['note'], row['row_version'], row['amount_cents']) == ('这是7月软件费用', 1, 12345)
    with Session(workspace.shadow) as db:
        stored = db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch))
        assert stored.payload == {'id': 'fee-1', 'amount_cents': 12345}
        assert store.digest(stored.payload) == stored.content_hash
        notes = db.scalars(select(UnifiedFinanceNote)).all()
        assert len(notes) == 1 and notes[0].author == 'user-1'
        assert db.get(UnifiedFinanceControl, 'publication').revision == 1


@pytest.mark.parametrize('key,row_id,expected', [
    ('expenses', 'missing', 404), ('missing-table', 'fee-1', 404),
    ('business_relationships__changes', 'fee-1', 400),
])
def test_notes_cannot_create_phantom_or_readonly_records(workspace, key, row_id, expected):
    batch = workspace.seed(datasets={'components': [{'id': 'fee-1', 'amount_cents': 100}]})
    response = workspace.client.post(f'{PREFIX}/notes', json={'batch_id': batch,
        'table_key': key, 'row_id': row_id, 'note': '不应写入', 'expected_row_version': 0},
        headers=workspace.headers())
    assert response.status_code == expected
    with Session(workspace.shadow) as db:
        assert db.scalars(select(UnifiedFinanceNote)).all() == []


@pytest.mark.parametrize('path', ['/status', '/catalog', '/batches',
                                 '/batches/1/results?table_key=reports_monthly', '/batches/1/archive', '/notes'])
@pytest.mark.parametrize('identity,expected', [(None, 401), ('invalid', 401),
                                              (2, 403), (3, 403), (4, 403)])
def test_all_endpoints_keep_real_auth_and_admin_guard(workspace, path, identity, expected):
    headers = {} if identity is None else ({'Authorization': 'Bearer invalid'}
               if identity == 'invalid' else workspace.headers(identity))
    if path == '/notes':
        response = workspace.client.post(PREFIX + path, headers=headers,
            json={'batch_id': 1, 'table_key': 'expenses', 'row_id': 'x',
                  'note': 'rejected', 'expected_row_version': 0})
    else:
        response = workspace.client.get(PREFIX + path, headers=headers)
    assert response.status_code == expected


@pytest.mark.parametrize('params', [{'offset': -1}, {'limit': 0}, {'limit': 501},
                                    {'from_month': 'June'}, {'to_month': '2026-99'},
                                    {'from_month': '2026-08', 'to_month': '2026-06'}])
def test_invalid_ranges_are_rejected_instead_of_returning_misleading_empty_totals(workspace, params):
    batch = workspace.seed()
    assert get_result(workspace, batch, **params).status_code == 422


def test_unknown_batch_and_table_have_explicit_not_found(workspace):
    batch = workspace.seed()
    assert get_result(workspace, batch + 1).status_code == 404
    assert get_result(workspace, batch, 'missing-table').status_code == 404


def test_archive_download_returns_exact_compressed_evidence_only_to_admin(workspace, tmp_path, monkeypatch):
    batch=workspace.seed()
    root=tmp_path/'private-state'; (root/'archives').mkdir(parents=True)
    content=gzip.compress(b'{"snapshot":{"source_version":"private-evidence"}}')
    (root/'archives'/f'{batch}.json.gz').write_bytes(content)
    monkeypatch.setattr(unified_finance_database,'state_directory',lambda:root)
    response=workspace.client.get(f'{PREFIX}/batches/{batch}/archive',headers=workspace.headers())
    assert response.status_code==200 and response.content==content
    assert response.headers['content-type']=='application/gzip'
    assert response.headers['cache-control']=='no-store'
    assert f'unified-finance-batch-{batch}.json.gz' in response.headers['content-disposition']
    assert workspace.client.get(f'{PREFIX}/batches/{batch}/archive',headers=workspace.headers(3)).status_code==403


def test_archive_requires_existing_batch_and_existing_file(workspace,tmp_path,monkeypatch):
    batch=workspace.seed()
    root=tmp_path/'private-state'; (root/'archives').mkdir(parents=True)
    (root/'archives'/f'{batch+1}.json.gz').write_bytes(b'not-a-valid-batch')
    monkeypatch.setattr(unified_finance_database,'state_directory',lambda:root)
    for target in (batch,batch+1):
        assert workspace.client.get(f'{PREFIX}/batches/{target}/archive',headers=workspace.headers()).status_code==404
    assert workspace.client.get(f'{PREFIX}/batches/not-an-integer/archive',headers=workspace.headers()).status_code==422


def test_archive_rejects_file_resolution_outside_the_exact_batch_path(workspace,tmp_path,monkeypatch):
    from pathlib import Path
    batch=workspace.seed()
    root=tmp_path/'private-state'; (root/'archives').mkdir(parents=True)
    outside=tmp_path/'outside.json.gz'; outside.write_bytes(b'private-outside')
    monkeypatch.setattr(unified_finance_database,'state_directory',lambda:root)
    original_resolve=Path.resolve
    def redirected(path,*args,**kwargs):
        if path.name==f'{batch}.json.gz':
            return outside
        return original_resolve(path,*args,**kwargs)
    monkeypatch.setattr(Path,'resolve',redirected)
    response=workspace.client.get(f'{PREFIX}/batches/{batch}/archive',headers=workspace.headers())
    assert response.status_code==404 and b'private-outside' not in response.content


def test_note_save_records_immutable_source_anchor_and_remains_pending(workspace):
    batch=workspace.seed(datasets={'components':[{'id':'fee-1','amount_cents':12345}]})
    response=workspace.client.post(f'{PREFIX}/notes',json={'batch_id':batch,'table_key':'expenses',
        'row_id':'fee-1','note':'AI与软件 2026-07','expected_row_version':0},headers=workspace.headers())
    assert response.status_code==200 and response.json()['status']=='saved_pending_reconciliation'
    with Session(workspace.shadow) as db:
        context=store.control(db,f"note_context:{response.json()['note_id']}")
        original=db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id==batch,
            UnifiedFinanceRow.table_key=='components'))
        assert context.payload['batch_id']==batch
        assert context.payload['original_row_hash']==original.content_hash
        assert original.payload['amount_cents']==12345


def test_note_processing_reason_is_visible_but_old_outcome_cannot_approve_new_note(workspace):
    batch=workspace.seed(datasets={'components':[{'id':'fee-1','amount_cents':12345}]})
    payload={'batch_id':batch,'table_key':'expenses','row_id':'fee-1','note':'AI费用','expected_row_version':0}
    saved=workspace.client.post(f'{PREFIX}/notes',json=payload,headers=workspace.headers()).json()
    with Session(workspace.shadow) as db:
        db.add(UnifiedFinanceControl(key=f"note_latest_outcome:{saved['note_id']}",revision=1,payload={
            'table_key':'components','row_id':'fee-1','note_id':saved['note_id'],'row_version':1,
            'state':'needs_detail','reason':'请在同一列补费用月份','action':'补月份'}))
        db.commit()
    row=get_result(workspace,batch,'expenses').json()['rows'][0]
    assert row['note_state']=='needs_detail' and row['note_reason']=='请在同一列补费用月份'
    assert row['amount_cents']==12345
    changed=workspace.client.post(f'{PREFIX}/notes',json={**payload,'note':'2026-07 AI费用','expected_row_version':1},headers=workspace.headers())
    assert changed.status_code==200
    current=get_result(workspace,batch,'expenses').json()['rows'][0]
    assert current['note']=='2026-07 AI费用' and 'note_state' not in current


def test_unchanged_note_requires_explicit_reconfirmation_after_cash_changes(workspace):
    def datasets(amount):
        return {'components':[{'id':'fee-1','amount_cents':amount}],
                'input_components':[{'id':'fee-1','source_basis':{'payment_cash_id':'alipay:1'}}],
                'input_cash_events':[{'id':'alipay:1','source_id':'alipay_flows:1',
                    'date':'2026-07-01','account_id':'main','amount_cents':-amount}]}
    first_batch=workspace.seed(datasets=datasets(1000))
    payload={'batch_id':first_batch,'table_key':'expenses','row_id':'fee-1',
             'note':'2026-07 AI软件订阅','expected_row_version':0}
    first=workspace.client.post(f'{PREFIX}/notes',json=payload,headers=workspace.headers())
    assert first.status_code==200 and first.json()['row_version']==1
    changed_batch=workspace.seed(datasets=datasets(1100),version='changed-cash')
    current={**payload,'batch_id':changed_batch,'expected_row_version':1}
    ordinary=workspace.client.post(f'{PREFIX}/notes',json=current,headers=workspace.headers())
    assert ordinary.status_code==409
    assert ordinary.json()['detail']=='note_anchor_changed_reaffirm_with_new_revision'
    confirmed=workspace.client.post(f'{PREFIX}/notes',json={**current,'force_revision':True},headers=workspace.headers())
    assert confirmed.status_code==200 and confirmed.json()['row_version']==2
    assert confirmed.json()['note_id']!=first.json()['note_id']
    replay=workspace.client.post(f'{PREFIX}/notes',json={**current,'force_revision':True},headers=workspace.headers())
    assert replay.status_code==409 and replay.json()['detail']=='note_conflict_reload'
    with Session(workspace.shadow) as db:
        old_context=store.control(db,f"note_context:{first.json()['note_id']}").payload
        new_context=store.control(db,f"note_context:{confirmed.json()['note_id']}").payload
        assert old_context['batch_id']==first_batch and old_context['cash_anchor']['amount_cents']==-1000
        assert new_context['batch_id']==changed_batch and new_context['cash_anchor']['amount_cents']==-1100
        notes=db.scalars(select(UnifiedFinanceNote).order_by(UnifiedFinanceNote.id)).all()
        assert len(notes)==2 and notes[0].note==notes[1].note==payload['note']
        originals=db.scalars(select(UnifiedFinanceRow).where(UnifiedFinanceRow.table_key=='input_cash_events').order_by(UnifiedFinanceRow.batch_id)).all()
        assert [r.payload['amount_cents'] for r in originals]==[-1000,-1100]


def test_master_preview_only_after_receipt_and_409_on_drift(workspace):
    from app.models.unified_finance import UnifiedFinanceBatch
    from app.services import unified_finance_parameters as master
    bid = workspace.seed()
    with Session(workspace.shadow) as db:
        batch = db.get(UnifiedFinanceBatch,bid)
        batch.source_manifest = {**batch.source_manifest, "requires_feishu_amounts":True}
        db.commit()
    assert get_result(workspace,bid).status_code == 409
    with Session(workspace.shadow) as db:
        batch = db.get(UnifiedFinanceBatch,bid)
        data = {"months":{x["id"]:{"profit_cents":x["profit_cents"]} for x in MONTHS}}
        sig = master.persist_amounts(db,batch,data)
        batch.verification={**batch.verification,"feishu_amounts_hash":sig}
        db.commit()
    response = get_result(workspace,bid,from_month="2026-07",to_month="2026-07")
    assert response.status_code==200 and response.json()["rows"][0]["profit_cents"]==12000
    with Session(workspace.shadow) as db:
        receipt = store.control(db,f"feishu_amounts:{bid}")
        receipt.payload={**receipt.payload, "batch_id":bid+1}
        db.commit()
    assert get_result(workspace,bid).status_code==409


def test_default_reviewed_batch_and_all_draft_pages(workspace):
    from datetime import datetime
    from app.services import unified_finance_parameters as master
    old = workspace.seed(version="pre-master")
    checked = workspace.seed(version="verified")
    draft = workspace.seed(version="awaiting")
    with Session(workspace.shadow) as db:
        batch = db.get(UnifiedFinanceBatch,checked)
        sig = master.persist_amounts(db,batch,{"months":{r["id"]:{"profit_cents":r["profit_cents"]} for r in MONTHS}})
        batch.verified_at = datetime.now()
        batch.verification = {"feishu_amounts_hash":sig, "state":"financial_blocked"}
        pending = db.get(UnifiedFinanceBatch,draft)
        pending.source_manifest = dict(pending.source_manifest,requires_feishu_amounts=True)
        db.commit()
    status = workspace.client.get(f"{PREFIX}/status",headers=workspace.headers()).json()
    assert status["latest_batch"]["id"]==draft and status["reviewed_batch"]["id"]==checked
    assert get_result(workspace,checked).status_code==200
    for bid in (old,draft):
        for key in ("reports_monthly","calculation_11","control_08"):
            assert get_result(workspace,bid,key).status_code==409
        for tab in ("account-controls","parameters"):
            assert workspace.client.get(f"{PREFIX}/batches/{bid}/{tab}",headers=workspace.headers()).status_code==409
