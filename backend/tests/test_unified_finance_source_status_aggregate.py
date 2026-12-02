"""SQL status aggregation preserves full history without loading detail rows."""
from copy import deepcopy
import json

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, event

from app.services.unified_finance_source_catalog import (
    STATUS_AGGREGATE_GROUPS, build_catalog_sources, capture_catalog_tables,
    status_aggregates,
)
from app.services.unified_finance_source import build_snapshot, snapshot_from_session


def populate(db, *, count=1201):
    meta = MetaData()
    tables = {}
    for name, (groups, date_field) in STATUS_AGGREGATE_GROUPS.items():
        tables[name] = Table(name, meta, Column('id', Integer, primary_key=True),
            *[Column(field, String) for field in groups], Column(date_field, String),
            Column('duration_ms', Integer), Column('private_detail', String))
    meta.create_all(db.get_bind())
    for name, table in tables.items():
        group, date_field = STATUS_AGGREGATE_GROUPS[name]
        data = []
        for index in range(1, count + 1):
            data.append({'id': index, group[0]: ['alipay_ingest', 'other', None, '未登记'][index % 4],
                'status': ['ok', 'error', None][index % 3], date_field: f'2026-12-{index % 3 + 1:02d}T08:00:00',
                'duration_ms': index, 'private_detail': 'PRIVATE_SHOULD_NOT_BE_READ'})
        if data:
            data[0][date_field] = None
            data[-1][date_field] = '2026-11-01T01:00:00'  # Highest ID is not latest date.
            db.execute(table.insert(), data)
    db.commit()


@pytest.fixture()
def status_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    engine = create_engine('sqlite:///:memory:')
    with Session(engine) as db:
        yield db
    engine.dispose()


def frozen(tables, evidence=None):
    value = {'source_version': 'test', 'as_of': '2026-12-03', 'tables': tables}
    if evidence is not None:
        value['catalog_status_aggregates'] = evidence
    return value


def test_sql_summary_equals_full_python_history_and_preserves_total(status_db):
    populate(status_db)
    raw = capture_catalog_tables(status_db)
    old = build_catalog_sources(snapshot=frozen(raw))
    statements, commits = [], []
    event.listen(status_db.get_bind(), 'before_cursor_execute',
                 lambda c, u, sql, p, x, many: statements.append(sql))
    event.listen(status_db.get_bind(), 'commit', lambda c: commits.append(True))
    connection = status_db.connection()
    evidence = {}
    compact = capture_catalog_tables(status_db, status_evidence=evidence)
    assert status_db.connection() is connection
    assert commits == []
    assert set(STATUS_AGGREGATE_GROUPS).isdisjoint(compact)
    new = build_catalog_sources(snapshot=frozen(compact, evidence))
    for key in ('source__system_status', 'source__web_agent_status'):
        assert new[key]['rows'] == old[key]['rows']
        assert new[key]['financial_status'] == 'non_financial_status_only'
        assert '全历史SQL分组计数' in new[key]['message']
    for name, item in evidence.items():
        assert item['coverage']['total_count'] == 1201
        assert item['coverage']['first_id'] == 1
        assert item['coverage']['last_id'] == 1201
        assert item['latest_record_by_id']['id'] == 1201
        assert item['coverage']['last_at'] == '2026-12-03T08:00:00'
        assert item['latest_record_by_id'][item['date_field']] == '2026-11-01T01:00:00'
        assert item['detail_rows_captured'] == 0 and item['truncated'] is False
        assert sum(row['record_count'] for row in item['rows']) == 1201
        for row in item['rows']:
            assert row['status'] == 'source_summary'
            assert row['category'].endswith('：' + row['source_status'])
        sqls = [sql for sql in statements if 'FROM ' + name in sql]
        assert len(sqls) == 3
        assert 'GROUP BY' in sqls[0] and 'count(*)' in sqls[0]
        assert 'count(*)' in sqls[1] and 'LIMIT' in sqls[2]
        assert 'private_detail' not in ' '.join(sqls)
    assert all(sql.lstrip().split()[0].upper() in {'SELECT', 'PRAGMA'} for sql in statements)
    assert 'PRIVATE_' not in json.dumps({'snapshot': compact, 'evidence': evidence, 'sources': new})
    counts = {row['source_id']: row for row in new['source__data_catalog_status']['rows']}
    for name in STATUS_AGGREGATE_GROUPS:
        assert counts[name]['record_count'] == 1201
        assert counts[name]['status'] == 'aggregated'
        assert counts[name]['detail_rows_captured'] == 0


def test_missing_and_empty_aggregate_are_distinct(status_db):
    missing = build_catalog_sources(snapshot=frozen({}))['source__web_agent_status']
    assert missing['status'] == 'source_missing'
    populate(status_db, count=0)
    evidence = {}
    tables = capture_catalog_tables(status_db, status_evidence=evidence)
    value = frozen(tables, evidence)
    status_aggregates(value)
    empty = build_catalog_sources(snapshot=value)['source__web_agent_status']
    assert empty['status'] == 'connected_empty'
    assert empty['missing_tables'] == []
    assert empty['aggregate_evidence']['scheduled_job_runs']['coverage']['total_count'] == 0


@pytest.mark.parametrize('mutation', ['total', 'row_count', 'duplicate', 'truncate', 'latest', 'extra_table', 'detail_overlap', 'wrong_container'])
def test_bad_aggregate_cannot_be_relabelled_complete(status_db, mutation):
    populate(status_db, count=8)
    evidence = {}
    tables = capture_catalog_tables(status_db, status_evidence=evidence)
    value = frozen(tables, evidence)
    item = evidence['system_health_logs']
    if mutation == 'total': item['coverage']['total_count'] += 1
    elif mutation == 'row_count': item['rows'][0]['record_count'] = -1
    elif mutation == 'duplicate': item['rows'].append(deepcopy(item['rows'][0]))
    elif mutation == 'truncate': item['truncated'] = True
    elif mutation == 'latest': item['latest_record_by_id']['id'] = 0
    elif mutation == 'extra_table': evidence['orders'] = deepcopy(item)
    elif mutation == 'detail_overlap': value['tables']['system_health_logs'] = []
    elif mutation == 'wrong_container': value['catalog_status_aggregates'] = []
    with pytest.raises(ValueError, match='catalog_status_aggregate'):
        build_catalog_sources(snapshot=value)


def test_session_path_uses_aggregate_without_altering_financial_version(db_session):
    from app.models.system_health import SystemHealthLog
    from app.models.scheduled_job import ScheduledJobRun
    from datetime import datetime
    db_session.add(SystemHealthLog(check_name='db', status='ok', duration_ms=1))
    db_session.add(ScheduledJobRun(job_id='alipay_ingest', job_label='取数状态', status='ok', started_at=datetime(2026, 12, 3),
                                   completed_at=datetime(2026, 12, 3)))
    db_session.commit()
    captured = snapshot_from_session(db_session)
    assert 'system_health_logs' not in captured['tables']
    assert 'scheduled_job_runs' not in captured['tables']
    first = build_snapshot(source=captured, as_of='2026-12-03')
    assert first['source_counts']['system_health_logs'] == 1
    replay = build_snapshot(source=first)
    for key in ('catalog_status_aggregates', 'source_counts', 'source_version',
                'financial_source_version', 'normalized', 'tables', 'source_datasets'):
        assert replay[key] == first[key]
    db_session.add(SystemHealthLog(check_name='db', status='error', duration_ms=2))
    db_session.commit()
    second = build_snapshot(db=db_session, as_of='2026-12-03')
    assert first['source_version'] != second['source_version']
    assert first['financial_source_version'] == second['financial_source_version']
    assert first['normalized'] == second['normalized']
    assert first['tables'] == second['tables']


@pytest.mark.parametrize('mutation', [
    'top_secret', 'coverage_secret', 'nested_latest', 'nested_group', 'missing_latest',
    'missing_dates', 'reverse_ids', 'impossible_id_span', 'reverse_dates', 'group_future',
    'latest_future', 'missing_group_dates', 'opaque_group_id', 'group_identity_mismatch',
])
def test_frozen_metadata_rejects_private_or_inconsistent_evidence(status_db, mutation):
    populate(status_db, count=8)
    evidence = {}
    tables = capture_catalog_tables(status_db, status_evidence=evidence)
    tables['users'] = []
    value = frozen(tables, evidence)
    item = evidence['system_health_logs']
    if mutation == 'top_secret': item['private_detail'] = 'PRIVATE_DO_NOT_EXPORT'
    elif mutation == 'coverage_secret': item['coverage']['private_detail'] = 'PRIVATE_DO_NOT_EXPORT'
    elif mutation == 'nested_latest': item['latest_record_by_id']['duration_ms'] = {'private_detail': 'PRIVATE_DO_NOT_EXPORT'}
    elif mutation == 'nested_group': item['rows'][0]['check_name'] = {'private_detail': 'PRIVATE_DO_NOT_EXPORT'}
    elif mutation == 'missing_latest': item['latest_record_by_id'] = {'id': item['coverage']['last_id']}
    elif mutation == 'missing_dates': item['coverage'].pop('first_at')
    elif mutation == 'reverse_ids': item['coverage']['first_id'] = 9999
    elif mutation == 'impossible_id_span': item['coverage']['first_id'] = item['coverage']['last_id']
    elif mutation == 'reverse_dates': item['coverage']['first_at'] = '2099-01-01'
    elif mutation == 'group_future': item['rows'][0]['as_of'] = '2099-01-01'
    elif mutation == 'latest_future': item['latest_record_by_id']['created_at'] = '2099-01-01'
    elif mutation == 'missing_group_dates':
        for row in item['rows']: row['as_of'] = None
    elif mutation == 'opaque_group_id': item['rows'][0]['id'] = 'system_health_logs:summary:arbitrary'
    elif mutation == 'group_identity_mismatch': item['rows'][0]['check_name'] = 'wrong_existing_group'
    with pytest.raises(ValueError, match='catalog_status_aggregate'):
        build_snapshot(source=value)


def test_group_status_is_visible_in_projected_category_for_raw_and_sql(status_db):
    from app.services.unified_finance_directory import project_table
    populate(status_db, count=8)
    raw = capture_catalog_tables(status_db)
    evidence = {}
    compact = capture_catalog_tables(status_db, status_evidence=evidence)
    for source in (frozen(raw), frozen(compact, evidence)):
        source['source_datasets'] = build_catalog_sources(snapshot=source)
        for dataset in ('source__system_status', 'source__web_agent_status'):
            spec = {'dataset': dataset, 'table_key': dataset, 'name': '运行状态'}
            projected = project_table(spec, source, {}, 7)
            expected = source['source_datasets'][dataset]['rows']
            assert len(projected) == len(expected)
            for raw_row, row in zip(expected, projected):
                assert row['分类'] == raw_row['category']
                assert raw_row['source_status'] in row['分类']
                assert str(raw_row['record_count']) in row['内容/订单']
