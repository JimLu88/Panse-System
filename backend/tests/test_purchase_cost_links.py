from decimal import Decimal as D
from datetime import date
import pytest
from sqlalchemy import select
from app.models.order import Order, OrderAccessoryItem, PartPurchase
from app.models.material import Material
from app.models.bom import BomLine
from app.models.pricing import PricingSku
from app.models.pricing_ext import PricingSkuCosts
from app.models.finance import AlipayFlow
from app.models.purchase_cost_link import PurchasedProduct, PurchaseCostEvent
from app.services import purchase_cost_link_service as svc
from app.services import accessory_checklist_service as checklist
from app.services import order_financials as finance
from app.services import parts_recon_service as recon


def setup(db, count=1, total='80', finished=False):
    db.add(PricingSku(product_code='PPS123',sku_code='PPS12311',sku='标准',factory_cost=D(1000),
        physical_cost=D(1000),wood_cost=D(900),external_parts_cost=D(0 if finished else 100)))
    if finished:
        db.add(PurchasedProduct(product_code='PPS123',basis='用户确认外购'))
    else:
        db.add(Material(code='AC-L',name='本款｜灯带',unit='条',price=D(50),category='五金'))
        db.flush()
        db.add(BomLine(product_code='PPS123',sku_code='PPS12311',material_code='AC-L',qty_per_product=D(2)))
        db.add(PricingSkuCosts(sku_code='PPS12311',led_strip=D(100)))
    orders=[];items=[]
    for i in range(count):
        o=Order(platform='淘宝',order_no=f'ORDER{i}',product_code='PPS123',sku_code='PPS12311',
          status='paid',qty=1,paid_amount=D(2000),theoretical_cost=D(1000),est_parts=D(0 if finished else 100),
          order_date=date(2026,12,4),is_custom=False,is_refill=False)
        db.add(o);db.flush();orders.append(o)
        if not finished:
            item=OrderAccessoryItem(order_id=o.id,order_no=o.order_no,material_code='AC-L',qty_required=D(2),source='bom',status='未采购')
            db.add(item);db.flush();items.append(item)
    p=PartPurchase(purchase_no='P1',material_code='PPS12311' if finished else 'AC-L',qty=D(count if finished else 2*count),
        amount=D(total),total_amount=D(9999),payment_status='paid',alipay_flow_no='FLOW1')
    db.add(p)
    db.add(AlipayFlow(account='主力号',transaction_no='FLOW1',amount=-D(total)))
    db.commit()
    return orders,items,p


def test_link_cost_replaces_estimate_and_unlink_restores(db_session):
    db=db_session;o,items,p=setup(db);o=o[0];item=items[0]
    before=finance.physical_cost(o,db)
    assert before==1000
    checklist.update_item(db,item.id,part_purchase_id=p.id)
    evidence=svc.order_cost_evidence(db,o)
    assert evidence['status']=='verified'
    assert evidence['entries'][0]['allocated_amount']=='80.00'
    assert finance.physical_cost(o,db)==980
    assert o.actual_parts is None
    assert p.related_order_no==o.order_no
    checklist.update_item(db,item.id,status='已到货')  # omitted field must not unlink
    assert item.part_purchase_id==p.id
    checklist.update_item(db,item.id,part_purchase_id=None)
    assert p.related_order_no is None
    assert finance.physical_cost(o,db)==before
    assert len(list(db.scalars(select(PurchaseCostEvent))))==2


def test_complete_multi_order_allocation_conserves_cents_and_cancel_holds(db_session):
    db=db_session;orders,items,p=setup(db,count=3,total='100.00')
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert finance.physical_cost(orders[0],db)==1000
    for item in items[1:]:checklist.update_item(db,item.id,part_purchase_id=p.id)
    entries=[svc.order_cost_evidence(db,o)['entries'][0] for o in orders]
    assert sum(D(e['allocated_amount']) for e in entries)==100
    assert all(e['purchase_line_amount']=='100.00' and D(e['purchase_quantity'])==6 for e in entries)
    assert all(e['allocation_method']=='quantity_largest_remainder_cent_v1' for e in entries)
    assert sum(e['allocation_extra_cent'] for e in entries)==1
    assert all(D(e['allocated_amount'])==D(e['allocation_floor_cents']+e['allocation_extra_cent'])/100 for e in entries)
    assert sum(finance.physical_cost(o,db) for o in orders)==2800
    orders[1].status='cancelled';db.commit()
    assert svc.order_cost_evidence(db,orders[0])['status']=='pending_review'
    assert finance.physical_cost(orders[0],db)==1000


def test_rebind_restores_old_purchase_metadata(db_session):
    db=db_session;orders,items,p=setup(db)
    p.related_order_no='MANUAL';db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert 'MANUAL' in p.related_order_no
    assert svc.order_cost_evidence(db,orders[0])['status']=='pending_review'
    checklist.update_item(db,items[0].id,part_purchase_id=None)
    assert p.related_order_no=='MANUAL'


@pytest.mark.parametrize('change', ['missing_amount','unpaid','missing_flow','wrong_flow','missing_price','changed_qty','changed_estimate','wrong_sku','refund'])
def test_uncertain_evidence_never_changes_legacy_cost(db_session,change):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    if change=='missing_amount':p.amount=None
    if change=='unpaid':p.payment_status='unpaid'
    if change=='missing_flow':p.alipay_flow_no='MISSING'
    if change=='wrong_flow':p.amount=D(999)
    if change=='missing_price':db.scalar(select(Material)).price=None
    if change=='changed_qty':items[0].qty_required=D(3)
    if change=='changed_estimate':o.est_parts=D(101)
    if change=='wrong_sku':o.sku_code='PPS12399'
    if change=='refund':o.refund_amount=D(10)
    db.commit()
    assert svc.order_cost_evidence(db,o)['status']=='pending_review'
    assert finance.physical_cost(o,db)==finance._legacy_physical_cost_breakdown(o,db)['final']


def test_finished_goods_needs_no_bom_and_replaces_whole_factory_estimate(db_session):
    db=db_session;orders,_,p=setup(db,total='880',finished=True);o=orders[0]
    assert checklist.bom_match_status(db,o.id)['match_type']=='purchased_finished_goods'
    svc.bind(db,order_id=o.id,purchase_id=p.id,qty=1);db.commit()
    assert finance.physical_cost(o,db)==880
    assert o.actual_cost is None and o.actual_parts is None
    view=finance.factory_cost_view(o,db)
    assert view['wood']==880 and view['product']==880 and view['unallocated']==0
    assert view['estimated'] is False
    svc.bind(db,order_id=o.id,purchase_id=None);db.commit()
    assert finance.physical_cost(o,db)==1000


def test_duplicate_receipt_blocks_and_managed_links_not_legacy_aggregated(db_session):
    db=db_session;orders,items,p=setup(db)
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    result=recon.aggregate_related_purchases(db,apply=True)
    assert result['applied_count']==0
    assert orders[0].actual_parts is None
    db.add(PartPurchase(purchase_no='DUP',material_code=p.material_code,qty=p.qty,amount=p.amount,payment_status='paid',alipay_flow_no=p.alipay_flow_no))
    db.commit()
    assert svc.order_cost_evidence(db,orders[0])['status']=='pending_review'


def test_overallocation_rejected_atomically(db_session):
    db=db_session;orders,items,p=setup(db,count=2)
    p.qty=D(2);db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    with pytest.raises(ValueError,match='超过'):
        checklist.update_item(db,items[1].id,part_purchase_id=p.id)
    db.rollback()
    assert items[1].part_purchase_id is None
    assert p.related_order_no==orders[0].order_no


def test_finance_exact_sku_alias_and_missing_price_visible(db_session):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    db.add(BomLine(product_code='PPS123',sku_code='PPS12312',material_code='AC-L',qty_per_product=D(50)))
    db.commit()
    o.product_code='P123';o.sku_code='P12311'
    mi,bs,bp=recon._load_bom_and_materials(db)
    assert len(recon._order_bom_lines(o,bs,bp))==1
    o.sku_code='P12399'
    assert recon._order_bom_lines(o,bs,bp)==[]
    o.sku_code='P12311';o.ship_date=date(2026,12,4);o.status='shipped'
    db.scalar(select(Material)).price=None;db.commit()
    mi,bs,bp=recon._load_bom_and_materials(db)
    cons=recon._order_category_consumption(o,mi,bs,bp)
    assert cons['五金']['amount'] is None
    report=recon.bulk_material_recon(db)
    row=next(r for r in report['materials'] if r['key']=='五金')
    assert row['total_standard'] is None
    assert row['periods'][0]['missing_price_orders']==1


def test_invoice_line_amount_not_repeated_total_and_partial_orders_held(db_session):
    db=db_session;orders,_,p=setup(db)
    p.related_order_no=orders[0].order_no+' UNKNOWN';db.commit()
    mi,bs,bp=recon._load_bom_and_materials(db)
    real,_,_,pending=recon._allocate_purchases(db,mi,bs,bp)
    assert real=={} and pending
    assert recon._purchase_amount(p)==D(80)


def test_verified_new_link_still_deducts_monthly_cash_and_exports_warning(db_session):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    o.ship_date=date(2026,12,4);o.status='shipped';db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    report=recon.bulk_material_recon(db)
    row=next(r for r in report['materials'] if r['key']=='五金')['periods'][0]
    assert row['standard_consume']==20
    assert row['sporadic_excluded']==80
    export=recon.export_shipped_orders(db,year_month='2026-12',material_key='五金')
    assert export['orders'][0]['sporadic'] is True
    assert '80' in export['orders'][0]['sporadic_note']
    checklist.update_item(db,items[0].id,part_purchase_id=None)
    row=next(r for r in recon.bulk_material_recon(db)['materials'] if r['key']=='五金')['periods'][0]
    assert row['standard_consume']==100 and row['sporadic_excluded']==0


@pytest.mark.parametrize('disposition,kind', [('returned','refund'),('scrapped','scrap_loss'),('repaired','repair_fee')])
def test_supplier_return_invalidates_cost_monthly_cover_and_sales_cache(db_session,disposition,kind):
    from app.models.inventory import PartReturn
    from app.services.sales_rollup_service import _source_fingerprints
    db=db_session;orders,items,p=setup(db);o=orders[0]
    o.ship_date=date(2026,12,4);o.status='shipped';db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    before=_source_fingerprints(db,[o.order_date])
    assert finance.physical_cost(o,db)==980
    db.add(PartReturn(material_code=p.material_code,related_purchase_no=p.purchase_no,
        qty=1,disposition=disposition,amount_kind=kind,amount=D(40)))
    db.commit()
    evidence=svc.order_cost_evidence(db,o)
    assert evidence['status']=='pending_review'
    assert '退货、报废或维修' in evidence['entries'][0]['reason']
    assert finance.physical_cost(o,db)==1000
    row=next(r for r in recon.bulk_material_recon(db)['materials'] if r['key']=='五金')['periods'][0]
    assert row['standard_consume']==100 and row['sporadic_excluded']==0
    assert _source_fingerprints(db,[o.order_date])!=before
    assert o.actual_cost is None and o.actual_parts is None


@pytest.mark.parametrize('purchase_no,material_code,blocked', [('OTHER','AC-L',False),('P1','OTHER',False),('P1','',True)])
def test_supplier_return_requires_original_purchase_and_exact_or_missing_material(db_session,purchase_no,material_code,blocked):
    from app.models.inventory import PartReturn
    db=db_session;orders,items,p=setup(db)
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    db.add(PartReturn(material_code=material_code,related_purchase_no=purchase_no,
        qty=1,disposition='returned',amount_kind='refund'))
    db.commit()
    assert svc.order_cost_evidence(db,orders[0])['status']==('pending_review' if blocked else 'verified')


@pytest.mark.parametrize('name,field', [('珐琅板背板','back_panel'),('洞石岩板背板','back_panel'),
    ('洞石饰面板背板','back_panel'),('铝合金轨道','aluminum_rail'),('餐边柜连接片','connector')])
def test_confirmed_component_names_have_precise_cost_basis(db_session,name,field):
    db=db_session;orders,items,p=setup(db)
    db.scalar(select(Material)).name='整柜｜'+name
    costs=db.scalar(select(PricingSkuCosts));costs.led_strip=None;setattr(costs,field,D(100))
    db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert svc.order_cost_evidence(db,orders[0])['entries'][0]['component']==field
    assert finance.physical_cost(orders[0],db)==980


def test_http_link_unlink_permission_and_invalid_atomicity():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from types import SimpleNamespace
    from app.models import Base
    from app.database import get_db
    from app.dependencies import get_current_user
    from app.api.orders import router
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine,autoflush=False)
    with factory() as db:
        orders,items,p=setup(db);oid=orders[0].id;iid=items[0].id;pid=p.id
    def database():
        with factory() as db: yield db
    user=SimpleNamespace(username='test-operator',role='operator',is_active=True)
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[get_db]=database
    app.dependency_overrides[get_current_user]=lambda:user
    with TestClient(app) as client:
        url=f'/api/orders/accessories/{iid}'
        assert client.patch(url,json={'part_purchase_id':pid}).json()['part_purchase_id']==pid
        evidence=client.get(f'/api/orders/{oid}/purchase-cost-evidence').json()
        assert D(evidence['physical_cost'])==980
        assert evidence['applied_link_keys']==[f'accessory:{iid}']
        assert client.patch(url,json={'part_purchase_id':999,'status':'已到货'}).status_code==422
        with factory() as db:
            assert db.get(OrderAccessoryItem,iid).status=='未采购'
        user.role='factory'
        assert client.patch(url,json={'part_purchase_id':None}).status_code==403
        user.role='operator'
        assert client.patch(url,json={'part_purchase_id':None}).json()['part_purchase_id'] is None
        assert D(client.get(f'/api/orders/{oid}/purchase-cost-evidence').json()['physical_cost'])==1000
    engine.dispose()


def test_historical_pricing_does_not_silently_use_current_component_price(db_session):
    from app.services.pricing_version_service import record_dated_change
    db=db_session;orders,items,p=setup(db);o=orders[0]
    o.order_date=date(2026,11,1)
    record_dated_change(db,db.scalar(select(PricingSku)),date(2026,12,1))
    db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert '历史定价' in svc.order_cost_evidence(db,o)['entries'][0]['reason']
    assert finance.physical_cost(o,db)==1000


def test_bulk_purchase_number_exact_match_and_change_clears_old_link(db_session):
    db=db_session;orders,items,p=setup(db,count=2,total='160')
    checklist.bulk_update(db,[i.id for i in items],purchase_no=p.purchase_no,status='已下单')
    assert all(i.part_purchase_id==p.id for i in items)
    assert sum(finance.physical_cost(o,db) for o in orders)==1960
    checklist.bulk_update(db,[items[0].id],purchase_no='EXTERNAL-NOT-REGISTERED')
    assert items[0].part_purchase_id is None
    assert svc.order_cost_evidence(db,orders[0])['unlinked_purchase_items']
    assert finance.physical_cost(orders[1],db)==1000  # remaining quantity incomplete: no full-invoice copy


@pytest.mark.parametrize('total', ['0.06','0.01','1.03'])
def test_ten_order_small_allocations_nonnegative_conserved_stable(db_session,total):
    db=db_session;orders,items,p=setup(db,count=10,total=total)
    for item in reversed(items):
        checklist.update_item(db,item.id,part_purchase_id=p.id)
    shares,reason,_=svc._allocation(db,p)
    assert reason is None
    assert sum(shares.values())==D(total)
    assert min(shares.values())>=0
    assert max(shares.values())-min(shares.values())<=D('.01')
    assert svc._allocation(db,p)[0]==shares
    keys=sorted(shares)
    assert [shares[k] for k in keys]==sorted(shares.values(),reverse=True)


def test_mixed_import_suborders_do_not_replace_first_sku_estimate(db_session):
    from app.models.order import OrderDetail
    db=db_session;orders,items,p=setup(db);o=orders[0]
    db.add(OrderDetail(order_no=o.order_no,source='import',product_code=o.product_code,sku_code='PPS12312',qty=1))
    db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert '子单' in svc.order_cost_evidence(db,o)['entries'][0]['reason']
    assert finance.physical_cost(o,db)==1000


def test_generic_family_cannot_hide_missing_variant_price(db_session):
    from types import SimpleNamespace
    o=SimpleNamespace(product_code='PPS123',sku_code='PPS12399',qty=1,is_custom=False,sku='标准',parts_override=None)
    mi={'AC-A':{'name':'玻璃 100x50','category':'玻璃','price':D(10)},
        'AC-B':{'name':'玻璃 120x50','category':'玻璃','price':None}}
    bp={'PPS123':[('AC-A',D(1),'100x50','玻璃'),('AC-B',D(1),'120x50','玻璃')]}
    result=recon._order_category_consumption(o,mi,{},bp)
    assert result['玻璃']['amount'] is None


def test_factory_cost_components_follow_same_verified_replacement(db_session):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    o.wood_cost_est=D(900);db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    view=finance.factory_cost_view(o,db)
    assert view['wood']==900 and view['parts']==80 and view['product']==980
    assert view['wood']+view['parts']+view['packing']+view['unallocated']==view['product']


def test_sales_cache_rejects_stale_link_and_changed_payment(db_session):
    from app.services import sales_rollup_service as rollup
    db=db_session;orders,items,p=setup(db);o=orders[0]
    rollup.rollup_day(db,o.order_date);db.commit()
    assert rollup.query_summary(db,start=o.order_date,end=o.order_date)['cost']==1000
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    assert rollup.query_summary(db,start=o.order_date,end=o.order_date)=={}
    rollup.rollup_day(db,o.order_date);db.commit()
    assert rollup.query_summary(db,start=o.order_date,end=o.order_date)['cost']==980
    p.payment_status='unpaid';db.commit()
    assert rollup.query_summary(db,start=o.order_date,end=o.order_date)=={}


def test_cancelled_and_rebound_purchase_withdraws_monthly_cover(db_session):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    o.ship_date=date(2026,12,4);o.status='shipped';db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    mi,bs,bp=recon._load_bom_and_materials(db)
    assert recon._sporadic_covered(db,mi,bs,bp)
    o.refund_amount=D(1);db.commit()
    assert not recon._sporadic_covered(db,mi,bs,bp)
    o.refund_amount=D(0);db.commit()
    p2=PartPurchase(purchase_no='P2',material_code=p.material_code,qty=2,amount=D(70),payment_status='unpaid')
    db.add(p2);db.commit()
    checklist.update_item(db,items[0].id,part_purchase_id=p2.id)
    assert not recon._sporadic_covered(db,mi,bs,bp)
    assert p.related_order_no is None


def test_frozen_source_evidence_keeps_identity_amount_and_unlink(db_session):
    db=db_session;orders,items,p=setup(db);o=orders[0]
    checklist.update_item(db,items[0].id,part_purchase_id=p.id)
    snapshot=svc.snapshot_cost_evidence(db)
    assert len(snapshot)==1 and snapshot[0]['order_no']==o.order_no
    assert snapshot[0]['applied_delta']=='-20.00'
    assert snapshot[0]['applied_link_keys']==[f'accessory:{items[0].id}']
    assert not db.new and not db.dirty
    checklist.update_item(db,items[0].id,part_purchase_id=None)
    assert svc.snapshot_cost_evidence(db)==[]


def test_migration_seeds_only_confirmed_purchased_chairs(db_session):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.models.purchase_cost_link import PurchaseCostLink,PurchaseCostSource,PurchaseCostEvent,PurchasedProduct
    db=db_session
    for model in (PurchaseCostEvent,PurchaseCostSource,PurchaseCostLink,PurchasedProduct):
        model.__table__.drop(db.connection())
    path=Path(__file__).parents[1]/'alembic/versions/0164_purchase_cost_links.py'
    spec=importlib.util.spec_from_file_location('purchase_migration',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.op=Operations(MigrationContext.configure(db.connection()))
    module.upgrade()
    assert set(db.scalars(select(PurchasedProduct.product_code)))=={'PPS26220071018','PPS26220081020'}
    assert not list(db.scalars(select(PurchaseCostLink)))
    assert not list(db.scalars(select(Order)))


def test_legacy_allocation_does_not_drop_negative_remainder_and_overcharge(db_session):
    db=db_session;orders,_,p=setup(db,count=10,total='.06')
    p.related_order_no=' '.join(o.order_no for o in orders);db.commit()
    mi,bs,bp=recon._load_bom_and_materials(db)
    real,_,cover,_=recon._allocate_purchases(db,mi,bs,bp)
    assert sum(sum(c.values()) for c in real.values())==D('.06')
    assert sum(D(str(e['amount'])) for entries in cover.values() for e in entries)==D('.06')


def test_unlinked_audit_does_not_block_removing_obsolete_bom_item(db_session):
    from sqlalchemy import text
    from app.models.purchase_cost_link import PurchaseCostLink
    db=db_session
    orders,items,p=setup(db)
    db.execute(text('PRAGMA foreign_keys=ON'))
    item=items[0];key=f'accessory:{item.id}'
    checklist.update_item(db,item.id,part_purchase_id=p.id)
    checklist.update_item(db,item.id,part_purchase_id=None)
    db.delete(item);db.commit();db.expire_all()
    assert db.get(PurchaseCostLink,key).active is False
    assert db.get(PurchaseCostLink,key).accessory_item_id is None
    assert len(list(db.scalars(select(PurchaseCostEvent))))==2
