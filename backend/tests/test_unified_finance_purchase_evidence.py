from copy import deepcopy
import pytest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate, digest
from app.services.unified_finance_purchase_evidence import allocation_operands
from app.services.unified_finance_formula_extensions import build_extension_rows, expected_extension_values
from app.services.unified_finance_inventory_bridge import install_inventory_bridge
from app.services.unified_finance_inventory import install_inventory_formulas
from tests.test_unified_finance_formula_extensions import calculation
from tests.test_unified_finance_settlement_evidence import source, order, flow


def raw_purchase():
    raw=source(orders=[order(id=i,order_no=f'O{i}',sku_code=f'S{i}',est_parts='200') for i in (1,2)],
        alipay_flows=[flow(amount='-120',reconciliation_type='parts')],
        part_purchases=[dict(id=1,qty='2',amount='120',total_amount='120',purchase_no='P1',
            purchase_date='2026-07-01',payment_status='paid',alipay_flow_no='TX1',source_file_id=4)],
        purchase_cost_links=[],purchase_cost_sources=[],purchase_cost_events=[],purchased_products=[])
    raw['purchase_cost_evidence']=[]
    for i in (1,2):
        key=f'accessory:{i}';basis={'order_id':i,'est_parts':'200','estimate':'50'}
        raw['tables']['purchase_cost_links'].append(dict(key=key,purchase_id=1,order_id=i,qty='1',
            kind='accessory',active=True,basis=basis))
        raw['purchase_cost_evidence'].append(dict(order_id=i,order_no=f'O{i}',sku_code=f'S{i}',order_qty=1,
            applied_link_keys=[key],entries=[dict(link_key=key,purchase_id=1,kind='accessory',component='glass',
            qty='1',purchase_quantity='2',purchase_line_amount='120',allocated_amount='60',
            allocation_method='quantity_largest_remainder_cent_v1',
            replaced_estimate='50',flow_id=1,source_file_id=4,status='verified',basis=basis)]))
    return raw


def parts(result):
    return [c for c in result['datasets']['components'] if c['id'] in ('order:O1:parts','order:O2:parts')]


def test_empty_captured_purchase_source_is_known_without_changing_money():
    raw = raw_purchase()
    raw['tables']['purchase_cost_links'] = []
    raw['purchase_cost_evidence'] = []
    connected = calculate(build_snapshot(source=raw))
    assert connected['datasets']['purchase_cost_allocations'] == []
    for key in ('purchase_cost_links', 'purchase_cost_sources', 'purchase_cost_events', 'purchased_products'):
        raw['tables'].pop(key)
    legacy = calculate(build_snapshot(source=raw))
    assert 'purchase_cost_allocations' not in legacy['datasets']
    assert connected['totals'] == legacy['totals']
    assert {k: v for k, v in connected['datasets'].items() if k != 'purchase_cost_allocations'} == {
        k: sorted(v, key=lambda row: str(row.get('id', ''))) for k, v in legacy['datasets'].items()}
    assert connected['result_hash'] == digest({k: v for k, v in connected.items() if k != 'result_hash'})


def test_original_glass_scope_replaced_once_and_cross_month_payment_only_clears():
    raw=raw_purchase(); original=deepcopy(raw)
    snapshot=build_snapshot(source=raw); result=calculate(snapshot)
    assert [c['cost_cents'] for c in parts(result)]==[21000,21000]
    assert [c['paid_cents'] for c in parts(result)]==[6000,6000]
    assert [c['outstanding_cents'] for c in parts(result)]==[15000,15000]
    assert {c['month'] for c in parts(result)}=={'2026-06'}
    assert not result['datasets']['pending_clearings']
    assert sum(a['amount_cents'] for a in result['formula_inputs']['allocations'])==12000
    assert not any(e['code']=='expense_allocation_required' for e in result['datasets']['exceptions'])
    assert raw==original and snapshot==build_snapshot(source=original)
    assert calculate(snapshot)==result
    assert digest({k:v for k,v in result.items() if k!='result_hash'})==result['result_hash']


def test_zero_cent_largest_remainders_and_quantity_precision_conserve_total():
    result=allocation_operands(2,{str(i):'0.0001' for i in range(4)})
    assert [r['allocated_cents'] for r in result.values()]==[1,1,0,0]
    assert sum(r['allocated_cents'] for r in result.values())==2
    assert allocation_operands(101,{'a':'0.3','b':'0.7'})['a']['allocated_cents']==30


@pytest.mark.parametrize('change', ['unbind','partial','actual','sku','overpay','future','basis','proof','line_amount','allocation','same_scope','refund','method'])
def test_invalid_or_already_covered_scope_preserves_estimate(change):
    raw=raw_purchase()
    if change=='unbind':
        for r in raw['tables']['purchase_cost_links']: r['active']=False
    elif change=='partial':raw['tables']['part_purchases'][0]['qty']='3'
    elif change=='sku':raw['tables']['orders'][0]['sku_code']='CHANGED'
    elif change=='overpay':raw['tables']['alipay_flows'][0]['amount']='-100'
    elif change=='future':raw['tables']['alipay_flows'][0]['transaction_time']='2026-08-03'
    elif change=='basis':raw['tables']['orders'][0]['est_parts']='199'
    elif change=='proof':raw['purchase_cost_evidence'][0]['applied_link_keys']=[]
    elif change=='line_amount':raw['tables']['part_purchases'][0]['amount']='119'
    elif change=='allocation':raw['purchase_cost_evidence'][0]['entries'][0]['allocated_amount']='61'
    elif change=='refund':raw['tables']['orders'][0]['refund_amount']='1'
    elif change=='method':raw['purchase_cost_evidence'][0]['entries'][0]['allocation_method']='unknown'
    elif change=='same_scope':
        # A second valid link to the same part cannot remove its allowance twice.
        r=deepcopy(raw['tables']['purchase_cost_links'][0]);r['key']='second';r['qty']='0.5'
        raw['tables']['purchase_cost_links'][0]['qty']='0.5';raw['tables']['purchase_cost_links'].append(r)
    s=build_snapshot(source=raw)
    if change=='actual':
        c=next(c for c in s['normalized']['components'] if c['id']=='order:O1:parts')
        c['actuals']=[dict(id='inventory-original',start=0,quantity=1,amount_cents=18000,final=True,evidence='original')]
    result=calculate(s)
    first=parts(result)[0]
    assert first['cost_cents']==(18000 if change=='actual' else 19900 if change=='basis' else 20000)
    assert not any(a['id']=='allocation:purchase:accessory:1' for a in result['formula_inputs']['allocations'])


@pytest.mark.parametrize('disposition', ['returned','scrapped','repaired'])
@pytest.mark.parametrize('matching', [True,False])
def test_supplier_disposition_only_blocks_original_purchase_material(disposition, matching):
    raw=raw_purchase();raw['tables']['part_purchases'][0]['material_code']='GLASS'
    raw['tables']['part_returns']=[dict(id=1,related_purchase_no='P1',
        material_code='GLASS' if matching else 'OTHER', disposition=disposition,
        processed_at='2026-07-01',amount='10',qty='1',status='settled')]
    result=calculate(build_snapshot(source=raw))
    assert [c['cost_cents'] for c in parts(result)]==([20000,20000] if matching else [21000,21000])
    rows=result['datasets']['purchase_cost_allocations']
    assert all(r['status']==('pending_review' if matching else 'applied') for r in rows)
    if matching:assert all(r['return_ids']==[1] for r in rows)


def test_one_cent_split_keeps_zero_actual_valid_and_total_payment_once():
    raw=raw_purchase();raw['tables']['part_purchases'][0]['amount']='0.01'
    raw['tables']['alipay_flows'][0]['amount']='-0.01'
    for i,proof in enumerate(raw['purchase_cost_evidence']):
        proof['entries'][0].update(purchase_line_amount='0.01',allocated_amount='0.01' if i==0 else '0')
    result=calculate(build_snapshot(source=raw))
    assert [c['cost_cents'] for c in parts(result)]==[15001,15000]
    assert sum(a['amount_cents'] for a in result['formula_inputs']['allocations'])==1
    assert all(r['status']=='applied' for r in result['datasets']['purchase_cost_allocations'])


def test_procurement_table_uses_original_inputs_and_actual_join_not_python_output():
    s=build_snapshot(source=raw_purchase());result=calculate(s)
    calc=calculation();install_inventory_formulas(calc);install_inventory_bridge(calc)
    extra=build_extension_rows(calc,result,s)
    assert len(extra['calculation_11'])==2
    assert all(r['采购原额分']==12000 and r['分配数量单位']==1 and r['采购数量单位']==2 for r in extra['calculation_11'])
    assert all('实分摊分' not in r for r in extra['calculation_11'])
    receipt=calc.write_inputs(result,write=False)
    actual=receipt['foundation_13']['records']
    assert len(actual)==2 and all(r['实际分']==0 and r['使用采购公式']==1 for r in actual)
    expected=expected_extension_values(calc,result)
    assert all(v['实分摊分']==6000 for v in expected['calculation_11'].values())
    assert all(v['核算实际分']==6000 for v in expected['foundation_13'].values())


@pytest.mark.parametrize('table',['purchase_cost_links','purchase_cost_sources','purchase_cost_events','purchased_products'])
def test_new_source_rows_participate_in_financial_fingerprint(table):
    raw=raw_purchase();before=build_snapshot(source=raw)
    raw['tables'][table].append({'id':'new-fingerprint-only'})
    after=build_snapshot(source=raw)
    assert before['financial_source_version']!=after['financial_source_version']


@pytest.mark.parametrize('finished',[False,True])
def test_real_source_capture_replay_and_unlink_trigger(db_session, tmp_path, monkeypatch, finished):
    from datetime import datetime
    from sqlalchemy import event, select
    from sqlalchemy.orm import Session
    from app.models.finance import AlipayFlow
    from app.services import unified_finance_triggers as triggers
    from app.services import accessory_checklist_service as checklist
    from app.services import purchase_cost_link_service as procurement
    from app.services.unified_finance_source import snapshot_from_session
    from tests.test_purchase_cost_links import setup
    db=db_session;orders,items,p=setup(db,finished=finished)
    if not finished:
        orders[0].wood_cost_est=900
        orders[0].est_packing=orders[0].est_logistics=orders[0].est_install=0
    f=db.scalar(select(AlipayFlow)); f.transaction_time=datetime(2026,12,4,10)
    f.reconciliation_type='factory_payment' if finished else 'parts';db.commit()
    def bind(pid):
        if finished:
            procurement.bind(db,order_id=orders[0].id,purchase_id=pid,qty=1)
            db.commit()
        else:
            checklist.update_item(db,items[0].id,part_purchase_id=pid)
    root=tmp_path/'queue';monkeypatch.setattr(triggers,'state_directory',lambda:root)
    triggers.install_listeners()
    try:
        before=triggers.status(root)['revision']
        bind(p.id)
        assert triggers.status(root)['revision']>before
        statements=[]
        def capture(conn,cursor,statement,parameters,context,executemany): statements.append(statement.strip().split()[0].upper())
        event.listen(db.get_bind(),'before_cursor_execute',capture)
        try:
            raw=snapshot_from_session(db)
        finally:
            event.remove(db.get_bind(),'before_cursor_execute',capture)
        assert not set(statements)&{'INSERT','UPDATE','DELETE'}
        key=f'finished:{orders[0].id}' if finished else f'accessory:{items[0].id}'
        assert raw['purchase_cost_evidence'][0]['applied_link_keys']==[key]
        s=build_snapshot(source=raw,as_of='2026-12-04')
        result=calculate(s)
        cid=f'order:{orders[0].order_no}:'+('unallocated_product_cost' if finished else 'parts')
        target=next(c for c in result['datasets']['components'] if c['id']==cid)
        assert target['cost_cents']==8000 and target['paid_cents']==8000
        before=triggers.status(root)['revision']
        bind(None)
        assert triggers.status(root)['revision']>before
        removed=calculate(build_snapshot(db=db,as_of='2026-12-04'))
        target=next(c for c in removed['datasets']['components'] if c['id']==cid)
        assert target['cost_cents']==(100000 if finished else 10000) and target['paid_cents']==0
        from app.models.order import PartPurchase
        replacement=PartPurchase(purchase_no='P2',material_code=p.material_code,qty=p.qty,
            amount=90,total_amount=90,payment_status='paid',alipay_flow_no='FLOW2')
        db.add(replacement)
        db.add(AlipayFlow(account='主力号',transaction_no='FLOW2',amount=-90,
            transaction_time=datetime(2026,12,4,11),reconciliation_type=f.reconciliation_type))
        db.commit(); before=triggers.status(root)['revision']
        bind(replacement.id)
        assert triggers.status(root)['revision']>before
        rebound=calculate(build_snapshot(db=db,as_of='2026-12-04'))
        target=next(c for c in rebound['datasets']['components'] if c['id']==cid)
        assert target['cost_cents']==9000 and target['paid_cents']==9000
        assert [r['purchase_id'] for r in rebound['datasets']['purchase_cost_allocations'] if r['status']=='applied']==[replacement.id]
        assert orders[0].actual_parts is None
    finally:
        for name,callback in triggers._LISTENERS:
            if event.contains(Session,name,callback):event.remove(Session,name,callback)

def rock_receipt():
    return source(orders=[order(est_parts='232.80',sku_code='S',ship_date='2026-06-10',
            remark='2026-04-21起发货：每张砂白色岩板220元、3M胶9.30元、静音棉3.50元。')],
        pricing_sku=[dict(sku_code='S',external_parts_cost='240')],
        pricing_sku_costs=[dict(sku_code='S',rock_slab='220')],
        alipay_flows=[flow(amount='-1320',reconciliation_type='boguan_payment')],
        part_purchases=[dict(id=i,purchase_no=f'P{i}',material_code='M',supplier='S',qty='1',
                    related_order_no='O1' if i==1 else None,amount='220' if i==1 else '1100',
                    purchase_type='岩板纸单逐单已付' if i==1 else '岩板纸单待分配',alipay_flow_no='TX1',
                    payment_status='paid',purchase_date='2026-06-11',payment_date='2026-07-02') for i in (1,2)])


def test_paid_rock_slip_only_replaces_its_own_allowance():
    raw=rock_receipt()
    before=deepcopy(raw)
    result=calculate(build_snapshot(source=raw))
    c,=parts(result)
    assert (c['paid_cents'],c['outstanding_cents'],c['cost_cents'])==(22000,1280,23280)
    p,=result['datasets']['pending_clearings']
    assert p['pending_cents']==110000 and p['profit_added_cents']==0
    row,=result['datasets']['purchase_cost_allocations']
    assert row['allocated_cents']==row['replaced_estimate_cents']==22000 and row['status']=='applied'
    assert raw==before


@pytest.mark.parametrize('invalid', ['return','refund','unknown','partial','cancel','duplicate','other_flow',
    'stale','unpaid','detached','sku','price','quantity','date','note','supplier','missing_remark'])
def test_reject_ambiguous_historical_slip(invalid):
    raw=rock_receipt()
    t=raw['tables'];o=t['orders'][0];p,q=t['part_purchases']
    if invalid=='return':t['part_returns']=[dict(id=1,related_purchase_no='P1')]
    if invalid=='refund':o['refund_amount']='1'
    if invalid=='unknown':o['refund_amount']=None
    if invalid=='partial':q['amount']='1000'
    if invalid=='cancel':o['status']='cancelled'
    if invalid=='duplicate':t['part_purchases'].append(dict(p,id=3))
    if invalid=='other_flow':t['alipay_flows'].append(dict(t['alipay_flows'][0],id=2))
    if invalid=='stale':o['ship_date']='2026-03-01'
    if invalid=='unpaid':p['payment_status']='pending'
    if invalid=='detached':t['purchase_cost_links']=[dict(key='k',purchase_id=1,active=False)]
    if invalid=='sku':o['sku_code']='unmatched'
    if invalid=='price':p['amount']='200';q['amount']='1120'
    if invalid=='quantity':o['qty']=2
    if invalid=='date':p['payment_date']='2026-07-01'
    if invalid=='note':o['remark']=o['remark'].replace('9.30','9.00')
    if invalid=='supplier':q['supplier']='other'
    if invalid=='missing_remark':o['remark']=''
    assert not calculate(build_snapshot(source=raw))['datasets'].get('purchase_cost_allocations')


@pytest.mark.parametrize('changes', [
    {'material_code':'different'}, {'order_id':9}, {'order_no':'other'},
    {'qty_required':'2'}, {'qty_required':None}, {'part_purchase_id':9},
    {'is_factory_provided':True}, {'duplicate':True},
])
def test_rock_slip_conflict_never_retires_cash_or_changes_estimate(changes):
    raw = rock_receipt()
    item = dict(id=1, order_id=1, order_no='O1', material_code='M', qty_required='1.00')
    items = [dict(item, **changes)] if 'duplicate' not in changes else [item,dict(item,id=2)]
    raw['tables']['order_accessory_items'] = items
    before = deepcopy(raw)
    result = calculate(build_snapshot(source=raw))
    line, = parts(result)
    assert (line['paid_cents'],line['cost_cents']) == (0,23280)
    pending, = result['datasets']['pending_clearings']
    assert pending['pending_cents'] == 132000 and pending['profit_added_cents'] == 0
    proof, = result['datasets']['purchase_cost_allocations']
    assert proof['status'] == 'pending_review' and '保留预估' in proof['reason']
    from app.services.unified_finance_purchase_formulas import build_rows
    calc = calculation()
    check, = build_rows(calc, result)['calculation_11']
    assert check['已核销'] == 0 and check['预估替换已知'] == 0
    assert check['采购原额分'] == 22000
    assert raw == before


def test_rock_slip_exact_accessory_clears_only_the_verified_piece():
    raw = rock_receipt()
    raw['tables']['order_accessory_items'] = [
        dict(id=1, order_id=1, order_no='O1', material_code='M', qty_required='1.00',part_purchase_id=1),
        dict(id=2, order_id=2, order_no='O2', material_code='M', qty_required=8)]
    result = calculate(build_snapshot(source=raw))
    c, = parts(result)
    assert (c['paid_cents'],c['cost_cents']) == (22000,23280)
    proof, = result['datasets']['purchase_cost_allocations']
    assert proof['status'] == 'applied'
