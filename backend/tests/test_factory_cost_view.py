from datetime import date
from decimal import Decimal as D
import pytest
from app.models.order import Order, PartPurchase
from app.models.pricing import PricingSku
from app.models.pricing_ext import PricingSkuCosts
from app.services import order_financials as f
from app.services.parts_recon_service import _order_category_consumption
from app.services.verified_parts_cost import verified_rock_cost
from app.api.reports import _business_month, per_order_reconcile


def test_month_rows_add_without_transport_double_count(db_session):
    db = db_session
    o = Order(order_no='cost-view-1', platform='淘宝', status='signed', order_date=date(2026,6,2),
              paid_amount=D('3000'), actual_cost=D('1000'), wood_cost_est=D('1000'),
              actual_parts=D('352.03'), est_parts=D('240.90'), actual_packing=D('100'),
              actual_logistics=D('200'), actual_install=D('50'))
    db.add(o); db.commit()
    m = _business_month(db,2026,6)
    r = per_order_reconcile(year=2026,month=6,db=db,product_search=None)['rows'][0]
    assert m['factory_goods_cost'] == r['cost_goods'] == 1340.90
    assert m['freight_display'] == r['cost_freight'] == 200
    assert m['install_display'] == r['cost_install'] == 50
    assert D(str(r['cost_total'])) == sum(D(str(r[k])) for k in (
        'cost_goods','cost_freight','cost_install','cost_platform','cost_tax','cost_aftersales'))
    assert r['cost_estimated']


def purchase_case(db):
    o = Order(order_no='3307941483418122285',platform='淘宝',status='signed',qty=1,
              sku_code='SKU-ROCK', paid_amount=D('3000'),actual_cost=D('1000'),
              est_parts=D('232.80'),wood_cost_est=D('1000'),actual_parts=D('352.03'))
    db.add_all([o, PricingSku(sku_code='SKU-ROCK',product_code='PRODUCT',external_parts_cost=D('232.80')),
                PricingSkuCosts(sku_code='SKU-ROCK',rock_slab=D('220'))])
    p = PartPurchase(purchase_no='verified-slip-line',related_order_no=o.order_no,qty=D('1'),
                     amount=D('210'),total_amount=D('210'),payment_status='paid',
                     purchase_type='岩板纸单逐单已付',alipay_flow_no='payment-evidence',remark='Reviewed source slip row 1')
    db.add(p);db.commit()
    return o,p


def test_verified_component_replaces_only_its_allowance(db_session):
    o,p=purchase_case(db_session)
    verified=verified_rock_cost(db_session,o)
    assert verified['amount']==D('222.80')
    assert verified['remaining_estimate']==D('12.80')
    b=f.physical_cost_breakdown(o)
    assert b['final']==D('1222.80')
    assert b['parts_evidence']['purchase_nos']==[p.purchase_no]
    assert o.actual_parts==D('352.03')


def test_recorded_order_component_decision_survives_current_price_drift(db_session):
    o,p=purchase_case(db_session)
    sku=db_session.query(PricingSku).filter_by(sku_code=o.sku_code).one()
    sku.external_parts_cost=D('240')
    o.ship_date=date(2026,8,1)
    o.remark='2026-04-21起发货：每张砂白色岩板220元、3M胶9.30元、静音棉3.50元。'
    db_session.flush()
    v=verified_rock_cost(db_session,o)
    assert v['amount']==D('222.80')
    assert v['remaining_estimate']==D('12.80')
    assert v['estimate_basis']=='recorded_order_component_decision'
    o.est_parts=D('233.80')
    assert verified_rock_cost(db_session,o) is None


@pytest.mark.parametrize('field,value',[
    ('purchase_type','普通采购'),('payment_status','unpaid'),('alipay_flow_no',''),
    ('related_order_no','3307941483418122285 3306381708756020786'),('qty',D('2')),
    ('amount',None),
])
def test_unverified_or_ambiguous_purchase_keeps_estimate(db_session,field,value):
    o,p=purchase_case(db_session);setattr(p,field,value);db_session.commit()
    assert verified_rock_cost(db_session,o) is None
    assert f.physical_cost(o)==D('1232.80')


def test_explicit_material_cost_not_whole_furniture_or_addon(db_session):
    db=db_session
    o=Order(order_no='material20',platform='淘宝',status='signed',order_date=date(2026,6,1),
            paid_amount=D('30'),is_custom=True,theoretical_cost=D('20'),est_packing=D('170'),
            seller_memo='纯材料费用加价，成本设置为20',buyer_message='追加材料',customer_name='same-customer')
    db.add_all([o,Order(order_no='main',platform='淘宝',status='signed',paid_amount=D('2000'),customer_name='same-customer')]);db.commit()
    assert f.physical_cost(o)==D('20')
    assert f.physical_cost(o,db)==D('20')


def test_undivided_estimate_is_not_labelled_as_accessories():
    o=Order(order_no='unknown',theoretical_cost=D('1000'),paid_amount=D('2000'),est_packing=D('100'))
    v=f.factory_cost_view(o)
    assert v['parts']==0 and v['unallocated']==900 and v['packing']==100


def test_socket_override_metadata_not_treated_as_money():
    o=Order(order_no='socket',parts_override={'socket_addon_confirmed':True,'socket_qty':2,
            'supplier':'Xpower电力轨道','parts_unit_cost':55,'freight_per_order':8})
    parts=_order_category_consumption(o,{}, {}, {})
    assert parts['电力轨道']['amount']==110
    assert len(parts)==1


def test_fixed_socket_shipping_moves_out_of_factory_bill_without_changing_total():
    o=Order(order_no='fixed-socket',paid_amount=D('100'),remark='追加一个插座',is_refill=False)
    b=f.physical_cost_breakdown(o)
    assert b['cap_mode']=='插座追加固定'
    v=f.factory_cost_view(o,breakdown=b)
    assert v['parts']==55 and v['product']==55
    assert v['freight_embedded']==8
    assert b['final']==63


def test_financial_reports_do_not_reprice_mixed_custom_order_by_length(db_session,monkeypatch):
    from app.services import order_cost_service
    o=Order(order_no='mixed-table-cabinet',platform='淘宝',status='signed',
            order_date=date(2026,6,2),paid_amount=D('9000'),is_custom=True,
            theoretical_cost=D('6775.35'),remark='餐桌和窄柜合并',actual_parts=None)
    db_session.add(o);db_session.flush()
    def forbidden(*args,**kwargs):
        raise AssertionError('monthly/per-order accounting must not use a length-only SKU match')
    monkeypatch.setattr(order_cost_service,'regular_size_cost',forbidden)
    month=_business_month(db_session,2026,6)
    report=per_order_reconcile(year=2026,month=6,db=db_session,product_search=None)
    assert month['factory_goods_cost']==report['rows'][0]['cost_goods']
    assert month['factory_goods_cost']>=6775.35


def test_export_partial_refund_cap_uses_net_income_and_adds_columns_once(db_session):
    from app.api.reports import _build_reconcile_workbook_all
    o=Order(order_no='cap-refund',platform='淘宝',status='signed',
            order_date=date(2026,6,2),paid_amount=D('1000'),refund_amount=D('200'),
            theoretical_cost=D('1200'),is_custom=True,est_packing=D('170'))
    db_session.add(o);db_session.flush()
    r=per_order_reconcile(year=2026,month=6,db=db_session,product_search=None)['rows'][0]
    ws=_build_reconcile_workbook_all(db_session,[(2026,6)])['2026-06']
    assert r['cost_goods']==680
    assert sum(ws.cell(3,c).value for c in (7,8,9))==680
    assert ws['J3'].value=='=G3+H3+I3'
    assert ws['P3'].value=='=SUM(J3:O3)'
    assert round(680+sum(ws.cell(3,c).value or 0 for c in range(11,16)),2)==r['cost_total']
