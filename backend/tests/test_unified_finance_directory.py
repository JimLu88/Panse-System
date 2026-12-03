from copy import deepcopy
import json

import pytest

from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_directory import (
    FORMULA_OWNED, FOUNDATION_BINDINGS, directory_rows, display_plan,
    foundation_rows, project_table,
)
from app.services.unified_finance_schema import physical_specs


def test_large_details_roundtrip_unicode_without_extra_business_rows_or_amounts():
    from app.services.unified_finance_directory import split_long_details
    original=json.dumps({'价格':'玻璃😀'*20000,'quote':12345},ensure_ascii=False)
    rows=[{'记录编号':'current:price:1','金额':123.45,'详情':original},
          {'记录编号':'current:price:2','金额':8.2,'详情':'short'}]
    names=split_long_details(rows)
    assert rows[0]['详情']+''.join(rows[0][name] for name in sorted(names))==original
    assert len(rows)==2 and [r['金额'] for r in rows]==[123.45,8.2]
    assert all(len(v.encode('utf-8'))<=16000 for k,v in rows[0].items() if k=='详情' or k in names)
    assert rows[1]['详情']=='short'
    plan=display_plan({'table_key':'foundation_17'},rows[0])
    assert names<=set(plan['hidden_fields'])


def snapshot():
    return {'as_of': '2026-12-03', 'source_version': 'source-v1',
            'normalized': {}, 'source_datasets': {}, 'source_counts': {}}


def result():
    return {'formula_version': 'formula-v1', 'can_publish': False, 'datasets': {}}


def bindings():
    return {s['key']: {'app_token': 'APP123', 'table_id': f'tbl{i}'}
            for i, s in enumerate(physical_specs(get_catalog()))}


def test_master_directory_covers_every_independent_physical_table_once():
    catalog = get_catalog()
    output = directory_rows(catalog, bindings(), snapshot(), result(), 7)
    master = output['finance_results_directory']
    expected=149+len(catalog['support_tables'])+3
    assert len(master) == expected
    assert len({r['来源编号'] for r in master}) == expected
    assert len({r['表格链接']['link'] for r in master}) == expected
    assert all(r['批次'] == '7' for r in master)
    assert len(output['business_sources_directory']) == 68
    assert len(output['tools_status_directory']) == 26
    assert all('你的备注' not in row for row in master)


def test_unverified_physical_binding_has_no_invented_link():
    output = directory_rows(get_catalog(), {}, snapshot(), result(), 7)
    assert all('表格链接' not in row and '物理表身份尚未核实' in row['处理结果']
               for row in output['finance_results_directory'])


def test_duplicate_binding_cannot_hide_two_tabs_in_one_table():
    b = bindings()
    keys = list(b)
    b[keys[1]] = deepcopy(b[keys[0]])
    with pytest.raises(ValueError, match='directory_duplicate_physical_table'):
        directory_rows(get_catalog(), b, snapshot(), result(), 1)


def test_missing_source_count_is_unknown_and_empty_is_zero_records():
    s = snapshot()
    s['source_datasets'] = {'source__prepay_ledger': {'status': 'source_missing', 'rows': []},
                           'source__recon_snapshots': {'status': 'connected_empty', 'rows': []}}
    rows = {r['来源编号']: r for r in directory_rows(get_catalog(), bindings(), s, result(), 1)['finance_results_directory']}
    assert '记录数' not in rows['recon_center__prepay']
    assert '来源表缺失' == rows['recon_center__prepay']['处理结果']
    for spec in get_catalog()['tables']:
        if spec['dataset'] == 'source__recon_snapshots':
            assert rows[spec['table_key']]['记录数'] == 0


def test_support_formula_tables_are_owned_by_formula_writer_only():
    rows = foundation_rows(snapshot(), result(), 1)
    assert set(rows)=={s['table_key'] for s in get_catalog()['support_tables']}-FORMULA_OWNED
    assert not FORMULA_OWNED.intersection(rows)
    assert set(rows) | FORMULA_OWNED == {r['table_key'] for r in get_catalog()['support_tables']}
    assert rows['control_06']==[]  # Operational cases are finalized after verification.
    assert all(value for key,value in rows.items() if key!='control_06')
    assert '未按零计算' in rows['foundation_02'][0]['处理结果']
    assert '不代表所有检查通过' in rows['checks'][0]['处理结果']
    assert '核对草稿' in rows['control_04'][0]['处理结果']


def test_status_aggregate_coverage_does_not_claim_captured_log_details():
    import json
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from tests.test_unified_finance_source_status_aggregate import populate
    from app.services.unified_finance_source_catalog import capture_catalog_tables, catalog_record_counts
    engine = create_engine('sqlite:///:memory:')
    try:
        with Session(engine) as db:
            populate(db, count=4)
            aggregate = {}
            tables = capture_catalog_tables(db, status_evidence=aggregate)
        s = snapshot()
        s.update(tables=tables, catalog_status_aggregates=aggregate)
        s['source_counts'] = catalog_record_counts(s)
        rows = foundation_rows(s, result(), 7)['foundation_01']
        for name in aggregate:
            row = next(row for row in rows if row['来源编号'] == name)
            detail = json.loads(row['详情'])
            assert detail['record_count'] == 4
            assert detail['status'] == 'aggregated'
            assert detail['detail_rows_captured'] == 0
            assert detail['detail_location'] == 'original_erp_table'
            assert '全历史' in row['处理结果'] and '未复制逐条日志' in row['处理结果']
    finally:
        engine.dispose()


def test_actual_support_rows_are_mapped_without_mutating_sources():
    s = snapshot()
    s['normalized'] = {'cash_events': [{'id': 'C1', 'date': '2026-11-02', 'amount_cents': -1234}],
                       'receivables': [{'id': 'O1', 'settlement_fee_cents': None, 'expected_cents': 50000}],
                       'fixed_expenses': [], 'balance_sources': []}
    s['source_datasets']['source__order_details'] = {'status': 'connected',
        'rows': [{'id': 'order_details:1', 'order_no': 'O1', 'amount_cents': 50000}]}
    s['source_counts'] = {'orders': 1}
    before = deepcopy(s)
    rows = foundation_rows(s, result(), 9)
    assert rows['foundation_02'][0]['金额'] == -12.34
    assert rows['foundation_05'][0]['内容/订单'] == 'O1'
    assert rows['foundation_05'][0]['金额'] == 500
    assert '金额' not in rows['foundation_08'][0]
    assert '金额待核' in rows['foundation_08'][0]['处理结果']
    assert '实际来源已读取' in rows['foundation_15'][0]['处理结果']
    assert '原始文件全量覆盖须另有导出回执' in rows['foundation_01'][0]['处理结果']
    assert s == before


def test_published_state_requires_real_supplied_receipt():
    r = result(); r['can_publish'] = True
    assert '核对草稿' in foundation_rows(snapshot(), r, 1)['control_04'][0]['处理结果']
    row = foundation_rows(snapshot(), r, 1, publication={'id': 'receipt', 'status': 'published', 'batch_id': 1})['control_04'][0]
    assert '已提供本批发布回执' in row['处理结果']


def test_original_statement_controls_show_real_mismatch_and_do_not_copy_all_rows():
    s=snapshot()
    s['account_control_evidence']={'documents':[{'archive_id':8,'filename':'账单.csv','sha256':'a'*64,
        'account':'主力号','ok':True,'controls':{'row_count':2},'rows':[{'private_payload':'large-original-row'}]}],
        'controls':[{'account':'主力号','month':'2026-11','ok':False,'missing_rows':1,'extra_rows':0,
        'source_controls':{'row_count':2,'income_cents':10000,'expense_cents':3000,'opening_cents':0,'closing_cents':7000},
        'erp_controls':{'row_count':1,'income_cents':10000,'expense_cents':0}}]}
    before=deepcopy(s)
    rows=foundation_rows(s,result(),2)['foundation_01']
    document=next(r for r in rows if r['分类']=='原始账单')
    control=next(r for r in rows if r['分类']=='账户月核对')
    assert 'large-original-row' not in document['详情']
    assert '尚未核平' in control['处理结果'] and '系统缺 1 笔' in control['处理结果']
    assert '支出 30/0' in control['处理结果'] and '期初 0，期末 70' in control['处理结果']
    assert s==before


@pytest.mark.parametrize('bad', [None, True, '12345', 12345.6])
def test_unknown_source_amount_never_uses_smaller_alternative(bad):
    spec = {'table_key': 'source-test', 'name': '源资料', 'dataset': 'source__test'}
    s = snapshot(); s['source_datasets']['source__test'] = {'status': 'connected', 'rows': [
        {'id': 'one', 'amount_cents': bad, 'cost_cents': 100, 'pay_date': '2026-11-02'}]}
    row = project_table(spec, s, result(), 1)[0]
    assert '金额' not in row and '金额待核' in row['处理结果']
    assert row['日期'] == '2026-11-02'


def test_summary_counts_are_not_displayed_as_currency():
    spec = {'table_key': 'source-test', 'name': '状态', 'dataset': 'source__test'}
    s = snapshot(); s['source_datasets']['source__test'] = {'status': 'connected', 'rows': [
        {'id': 'summary', 'role': 'admin', 'record_count': 4}]}
    row = project_table(spec, s, result(), 1)[0]
    assert '4 条' in row['内容/订单'] and '金额' not in row


def test_default_view_has_one_input_and_hides_internal_fields():
    fields = ['内容/订单', '日期', '金额', '分类', '处理结果', '你的备注', '记录编号', '批次', '来源编号', '详情']
    plan = display_plan({'allowed_note': True, 'read_only': False}, fields)
    assert plan['editable_fields'] == ['你的备注']
    assert plan['primary_field'] == '内容/订单'
    assert set(plan['hidden_fields']) == {'记录编号', '批次', '来源编号', '详情'}
    assert plan['requires_permission_enforcement'] is True
    readonly = display_plan({'allowed_note': False, 'read_only': True}, fields)
    assert readonly['editable_fields'] == [] and '你的备注' in readonly['hidden_fields']


def test_monthly_primary_is_month_and_directory_has_no_note_input():
    m = display_plan({'dataset': 'months', 'allowed_note': True}, ['月份', '收入', '利润', '记录编号', '你的备注'])
    assert m['primary_field'] == '月份' and m['visible_fields'] == ['月份', '收入', '利润', '你的备注']
    d = display_plan({'key': 'finance_results_directory'}, ['内容/订单', '表格链接', '记录数', '记录编号', '你的备注'])
    assert d['visible_fields'] == ['内容/订单', '表格链接', '记录数'] and d['editable_fields'] == []


@pytest.mark.parametrize('rent,expected', [(12345, 123.45), (None, None)])
def test_monthly_rent_uses_exact_rent_field_and_keeps_unknown(rent, expected):
    spec={'table_key': 'reports_monthly', 'name': '月报', 'dataset': 'months'}
    r=result(); r['datasets']['months']=[{'id': '2026-11', 'month': '2026-11',
        'rent_cents': rent, 'fixed_cost_cents': 999999}]
    row=project_table(spec,snapshot(),r,1)[0]
    assert row.get('房租') == expected
def test_erp_annotation_is_projected_as_result_without_writing_human_column():
    from app.services.unified_finance_directory import project_table
    spec={'table_key':'sample','dataset':'expenses','name':'费用','allowed_note':True}
    snapshot={'normalized':{'note_resolutions':[{'table_key':'expenses','row_id':'x',
        'note_origin':'erp','note_text':'AI软件订阅','reason':'已按真实用途归类','action':'本批已处理'}]}}
    result={'datasets':{'expenses':[{'id':'x','amount_cents':1000,'category':'ai_software'}]}}
    rows=project_table(spec,snapshot,result,1)
    assert rows[0]['你的备注']==''
    assert 'ERP补充说明：AI软件订阅' in rows[0]['处理结果']
    assert '本批已处理' in rows[0]['处理结果']


def test_catalog_accepts_separate_directory_bindings_without_merging_tabs():
    from app.services.unified_finance_catalog import get_catalog
    c=get_catalog({'finance_results_directory':{'table_id':'tblDirectory','verified':True,
        'feishu_url':'https://my.feishu.cn/base/abc?table=tblDirectory&view=vewCurrent'}})
    assert len(c['tables'])==149
    assert c['directories'][0]['binding_status']=='verified'

