from copy import deepcopy

import pytest

from app.services.unified_finance_pricing import prepare_price_lineage, resolve_order_pricing, _lineage_digest
from app.services.unified_finance_source import build_snapshot, snapshot_from_session, SOURCE_TABLES
from tests.test_unified_finance_source import make_source, order


def lineage_case():
    amounts={'physical_cost':20000,'factory_cost':13000,'wood_cost':10000,
        'external_parts_cost':2000,'packaging_cost':1000,'logistics_cost':3000,'install_cost':4000}
    target={'id':3,'sku_code':'SKU1','product_code':'PPS1','period_start':'2026-01-01','period_end':'2026-06-01',
            **{k:str(v/100) for k,v in amounts.items()}}
    cells={k:{'sheet':'成本','row':9,'coordinate':f'{chr(65+i)}9','value':target[k]}
           for i,k in enumerate(amounts) if k!='physical_cost'}
    row={'target_table':'pricing_sku_version','target_id':'3','sku_code':'SKU1',
         'period_start':'2026-01-01','period_end':'2026-06-01','expected_costs_cents':amounts,
         'sources':[{'document_id':'original','relationship':'historical_reference_only','cells':cells,
                     'derived_fields':{'physical_cost':['factory_cost','logistics_cost','install_cost']},
                     'mapping':{'target_sku_code':'SKU1','source_sku':'尺寸A','source_product_code':'PPS1',
                                'evidence_sha256':'b'*64,'exact_sku_code_cell':{'value':'SKU1'}}}]}
    evidence={'schema':'product-price-source-lineage.v1','currency':'CNY',
        'source_documents':[{'document_id':'original','path':'D:/original.xlsx','sha256':'a'*64}],
        'rows':[row],'rows_sha256':_lineage_digest([row])}
    return make_source(orders=[order()],pricing_sku_version=[target]),evidence


def test_lineage_keeps_money_dates_and_raw_source_immutable_and_binds_source_version():
    raw,evidence=lineage_case();before=deepcopy(raw);old_evidence=deepcopy(evidence)
    plain=build_snapshot(source=raw);bound=build_snapshot(source=raw,product_lineage_evidence=evidence)
    a=plain['normalized']['price_snapshots'][0];b=bound['normalized']['price_snapshots'][0]
    assert a['unit_components_cents']==b['unit_components_cents']
    assert (a['effective_on'],a['version_id'],a['status'])==(b['effective_on'],b['version_id'],b['status'])
    assert b['source_lineage']['status']=='verified_original_cells'
    assert b['source_lineage']['sources'][0]['relationship']=='historical_reference_only'
    assert not b['source_lineage']['effective_date_proven_by_workbook']
    assert plain['financial_source_version']!=bound['financial_source_version']
    assert raw==before and evidence==old_evidence
    assert build_snapshot(source=bound)==bound


@pytest.mark.parametrize('change',[{'wood_cost':'99'},{'sku_code':'another-sku'},
                                  {'period_start':'2026-02-01'},{'period_end':'2026-07-01'}])
def test_changed_live_target_never_inherits_old_lineage(change):
    raw,evidence=lineage_case();raw['tables']['pricing_sku_version'][0].update(change)
    index=prepare_price_lineage(raw,evidence)
    assert index['pricing_sku_version','3']['status']=='stale_source_anchor'
    assert index['pricing_sku_version','3']['sources']==[]


@pytest.mark.parametrize('kind',[
    'wrong_original_money','wrong_cell_row','duplicate_cost_cell','wrong_sku_mapping',
    'wrong_original_sku','wrong_derived_total','duplicate_target','wrong_currency','unbound_rows',
])
def test_bad_original_evidence_is_rejected_even_if_its_row_hash_is_recomputed(kind):
    raw,evidence=lineage_case();row=evidence['rows'][0];proof=row['sources'][0]
    if kind=='wrong_original_money':proof['cells']['wood_cost']['value']='101'
    if kind=='wrong_cell_row':proof['cells']['wood_cost']['coordinate']='C10'
    if kind=='duplicate_cost_cell':proof['cells']['wood_cost']['coordinate']=proof['cells']['factory_cost']['coordinate']
    if kind=='wrong_sku_mapping':proof['mapping']['target_sku_code']='OTHER'
    if kind=='wrong_original_sku':proof['mapping']['exact_sku_code_cell']['value']='OTHER'
    if kind=='wrong_derived_total':row['expected_costs_cents']['physical_cost']=20001
    if kind=='duplicate_target':evidence['rows'].append(deepcopy(row))
    if kind=='wrong_currency':evidence['currency']='USD'
    if kind=='unbound_rows':row['sku_code']='OTHER'
    else:evidence['rows_sha256']=_lineage_digest(evidence['rows'])
    with pytest.raises(ValueError):prepare_price_lineage(raw,evidence)


def test_original_file_metadata_is_narrow_and_paths_stay_out_of_public_source_projection():
    assert {'imported_files','inventory_lock_ledger','product_stock_movement'}<=set(SOURCE_TABLES)
    raw=make_source(imported_files=[{'id':1,'kind':'alipay','stored_path':'imports/alipay/a.csv',
        'file_hash':'a'*64,'original_filename':'原账单.csv','uploaded_by':'not-required','raw_secret':'secret',
        'row_summary':{'inserted':2},'import_job_id':1}],inventory_lock_ledger=[{'id':1,'qty':2}],
        product_stock_movement=[{'id':1,'qty':3}])
    result=build_snapshot(source=raw)
    captured=result['tables']['imported_files'][0]
    assert captured['stored_path']=='imports/alipay/a.csv'
    assert 'uploaded_by' not in captured and 'raw_secret' not in captured
    for dataset in result.get('source_datasets',{}).values():
        for row in dataset.get('rows',[]):
            assert 'stored_path' not in row


def test_live_sql_capture_adds_exact_inventory_tables_and_only_required_archive_columns(db_session):
    from app.models.import_file import ImportedFile
    document=ImportedFile(kind='alipay',stored_path='imports/alipay/test.csv',
        original_filename='原账单.csv',file_hash='a'*64,uploaded_by='not-needed',
        row_summary={'account':'主力号','inserted':2})
    db_session.add(document);db_session.commit()
    result=snapshot_from_session(db_session)
    assert {'inventory_lock_ledger','product_stock_movement'}<=result['tables'].keys()
    captured=next(r for r in result['tables']['imported_files'] if r['id']==document.id)
    assert captured['row_summary']['account']=='主力号'
    assert 'uploaded_by' not in captured and 'source' not in captured
