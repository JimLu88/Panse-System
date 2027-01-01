"""Order facts are shared. Every monetary comparison runs on its own inputs."""
from datetime import datetime, date
from decimal import Decimal as D
from copy import deepcopy

import pytest

from app.api.reports import per_order_reconcile, _business_month
from app.models.order import Order, OrderDetail
from app.models.marketing import AfterSales
from app.models.finance import AlipayFlow
from app.models.pricing import PricingSku
from app.models.purchase_cost_link import PurchasedProduct
from app.services import order_financials as old
from app.services.legacy_order_evidence import report_refunds
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_return_disposal import apply_return_disposal_override
from app.services.unified_finance_settlement_evidence import margin_order_id, margin_mirrors

OID = "1234567890123456789"


def parent(**changes):
    return dict(dict(order_no=OID, platform='淘宝', status='paid', order_date=date(2026, 11, 9),
                     sku='中件家具定制', paid_amount=D('3450.48'), qty=172, refund_amount=D(0),
                     theoretical_cost=D(0)), **changes)


def child(key, spec, amount, **changes):
    return dict(dict(order_no=OID, sub_order_no=key, source='import', sku_name=spec,
                     qty=1, amount=D(amount), line_status='paid'), **changes)


def custom():
    return [child("a", "中件家具定制", "3300"),
            child("b", "1㎡", "150.48", qty=171, product_name="畔色木作 差价邮费补拍专链")]


def shadow(order, lines, **extra):
    return build_snapshot(source=dict(tables=dict(orders=[order], order_details=lines, **extra)),
                          as_of="2026-12-24")


def test_custom_price_units_ignored_on_both_paths(db_session):
    raw = parent(product_name='畔色木作 差价邮费补拍专链,家具定制',remark="本单含2个商品, 其余: 畔色木作 差价邮费补拍专链/1㎡×171")
    lines = custom() + [child(OID, None, '3450.48', qty=172)]
    sale = Order(**raw)
    db_session.add_all([sale] + [OrderDetail(**r) for r in lines])
    db_session.flush()
    assert old.physical_cost(sale, db_session) == D("2932.91")
    assert sale.theoretical_cost == 0 and sale.actual_cost is None
    s = shadow(raw, lines)
    prices = [r for r in s['normalized']['price_formula_rows'] if r['id'].endswith('custom_whole')]
    assert len(prices) == 1 and prices[0]['unit_amount_cents'] == 345048
    assert prices[0]['amount_cents'] == 293291
    assert len([c for c in s['normalized']['components'] if c['category']=='unallocated_product_cost']) == 1


@pytest.mark.parametrize("change", ["sku", "debit", "title", "duplicate", "qty", "status", "link",
                                     "freight", "other", "stored", "note", "transfer", "mixed", "specific"])
def test_reject_unproven_mixed_custom(change):
    o, lines = parent(), custom()
    if change=="sku": lines[0]['sku_code']='ABC'
    if change=="debit": lines[1]['refund_amount']=1
    if change=="title": lines[1]['product_name']="单独玻璃"
    if change=="duplicate": lines.append(dict(lines[1]))
    if change=="qty": lines[0]['qty']=0
    if change=="status": lines[1]['line_status']='closed'
    if change=="link": lines[0]['sub_order_no']=None
    if change=="freight": o['paid_amount']+=1
    if change=="other": lines[0]['sku_name']='大件家具定制'
    if change=="stored": o['theoretical_cost']=D('3200')
    if change=="note": o['remark']="差价已含主单"
    if change=="transfer": o['seller_memo']="成本归主订单 1900000000000000000"
    if change=="mixed": lines[0]['sku_name']="普通餐桌"
    if change=="specific": o['custom_surcharge']=10
    assert not any('custom_whole' in f['id'] for f in shadow(o,lines)['normalized']['price_formula_rows'])


def test_freight_closed_once_and_rate_from_parameters():
    lines = [child("a", "中件家具定制", "3296.43"), child("b", "小件家具定制", "1318.57")]
    sale = parent(paid_amount=D(4723), buyer_payable_amount=D(4615), buyer_freight=D(108))
    snap = build_snapshot(source={"tables":{"orders":[sale],"order_details":lines},
                          "settings":[{"key":"fin_custom_pct", "value_plain":"81"}]},as_of="2026-12-24")
    price = next(f for f in snap['normalized']['price_formula_rows'] if 'custom_whole' in f['id'])
    assert price['amount_cents'] == 382563
    assert price['quantity_numerator'] == 81


@pytest.mark.parametrize('late,expected',[(False,5700),(True,0)])
def test_dated_child_with_summary_disregards_duplicate_shipping(db_session,late,expected):
    sale=Order(**parent(sku='高台', sku_code='PPS2341003020114', product_name='升降桌,商家安装', qty=1, paid_amount=D("7040.92"),
        est_logistics=D(1400),est_install=D(300),buyer_freight=D(250), buyer_payable_amount=D("6790.92")))
    rows = [child('1','高台','6790.92',sku_code=sale.sku_code),child(OID,None,'6790.92')]
    price=PricingSku(sku_code=sale.sku_code,product_code="PPS23410030201", wood_cost=D(4850),external_parts_cost=0,
        logistics_cost=D(700),install_cost=D(150),packaging_cost=0,physical_cost=D(5700),
        updated_at=datetime(2026,12 if late else 10,1))
    db_session.add_all([sale,price]+[OrderDetail(**r) for r in rows])
    db_session.flush()
    p = old.physical_cost_breakdown(sale, db_session)
    assert p['final']==expected
    if expected:
        view=old.factory_cost_view(sale,db_session,breakdown=p)
        assert (view['freight_embedded'],view['install_embedded'],view['unallocated'])==(700,150,4850)
        assert view['estimated']
    assert sale.theoretical_cost == 0


def test_same_spec_plus_purchased_chair_only_if_peers_agree(db_session):
    sale = Order(**parent(sku_code='PFG2521102122211B1', sku='方桌', qty=1, theoretical_cost=None,
                          paid_amount=D('3236.04'),est_packing=150))
    rows = [child('a', '椅', '573.47',sku_code='PPS2622008102011'), child('b','方桌','2662.57',sku_code=sale.sku_code)]
    db_session.add_all([sale,PurchasedProduct(product_code='CHAIR',basis='外购'),
        PricingSku(product_code='CHAIR', sku_code='PPS2622008102011', physical_cost=465,wood_cost=465,
                   updated_at=datetime(2026,10,1))]+[OrderDetail(**r)for r in rows])
    for n in range(3):
        peer = Order(**parent(order_no=str(90000000000000+n), order_date=date(2026,9,2), sku_code=sale.sku_code,
            qty=1, theoretical_cost=2028, wood_cost_est=1300,est_parts=278,est_packing=150,est_logistics=250,est_install=50))
        db_session.add_all([peer,OrderDetail(**child(str(n),'方桌','2555',order_no=peer.order_no,sku_code=sale.sku_code))])
    db_session.flush()
    assert old.physical_cost(sale,db_session)==2493
    peer.est_parts = D(1)
    db_session.flush()
    assert old.physical_cost(sale,db_session)==0


def flow(amount, **changes):
    return dict(dict(account="企业号",transaction_type="其它",reconciliation_type="refund",transaction_no="t",
                related_order_no="T200P"+OID,remark="保证金退款-T200P"+OID,
                transaction_time=datetime(2026,12,1),amount=D(amount)),**changes)


def test_two_guarantee_debits_one_mirror_and_unrelated_compensation(db_session):
    sale = Order(**parent(paid_amount=210,qty=1,sku='普通',actual_cost=20))
    f1,f2=flow('-101'),flow('-109')
    m = dict(platform_order_no=OID,alipay_flow_no='t',reason="保证金退款-T200P"+OID,direct_compensation=101,second_visit_fee=9)
    db_session.add_all([sale,AlipayFlow(**f1),AlipayFlow(**f2),AfterSales(**m)])
    db_session.flush()
    values=report_refunds(db_session,today=date(2026,12,24))
    assert values[OID]==(D(210),D(101))
    assert old.report_terms(sale,values,D(110)) == (210,9)
    assert old.report_terms(sale,report_refunds(db_session,today=date(2026,11,30)),D(110)) == (0,110)
    report=old.accounting_summary(db_session,date(2026,11,1),date(2026,11,30))
    assert (report['revenue'],report['aftersales'],report['count'])==(0,9,0)
    assert _business_month(db_session,2026,11)['real_order_count'] == 0
    assert _business_month(db_session,2026,11)['net_profit']==per_order_reconcile(2026,11,db_session)['subtotal']['period_net_profit']
    from app.services import sales_analytics as sales
    assert sales.date_summary(db_session, on_date=sale.order_date)["order_count"] == 0
    period = dict(start=sale.order_date, end=sale.order_date)
    sub = sales.summary(db_session, **period)
    assert (sub.order_count, sub.revenue, sub.net_profit) == (0, 0, -report["order_cost"])
    assert sales.product_breakdown(db_session, **period)[0]["qty"] == 0
    assert sale.refund_amount==0
    s=shadow(parent(paid_amount=210,qty=1,sku="普通",actual_cost=20),[],
        alipay_flows=[dict(f1,id=1),dict(f2,id=2)],after_sales=[dict(m,id=9)])
    assert [x['amount_cents']for x in s['normalized']['refunds']]==[21000]
    assert len([x for x in s['normalized']['components'] if x['category']=='aftersales'])==1
    sale.refund_amount=D(60)
    assert old.report_terms(sale,values,D(110))==(60,110)


@pytest.mark.parametrize("change", [dict(platform_order_no="1234"),dict(transaction_no=""),dict(remark="保证金退款-消费券 T200P"+OID),
                                    dict(reconciliation_type="other"),dict(remark="保证金退款-T200P"+OID+" T200P888")])
def test_payment_conflict_does_not_change_revenue(change):
    assert margin_order_id(flow('-10',**change)) is None


def test_no_double_release_of_same_mirror():
    m=dict(id=1, reason="保证金退款-",direct_compensation=10,alipay_flow_no='t')
    assert margin_mirrors([('t',1000)],[m,dict(m,id=2),dict(m,id=3,direct_compensation=9)])=={1}


def test_parts_without_factory_invoice_survive_refund():
    sale = parent(sku='标准柜',actual_parts=D(260),actual_packing=D(50),refund_amount=D('3450.48'))
    s=shadow(sale,[])
    n=s['normalized']
    assert n['return_disposals'][0]['has_wood_bill'] is False
    assert n['return_disposals'][0]['parts_incurred_cents']==26000
    assert n['return_disposals'][0]['total_loss_cents']==31000
    assert not apply_return_disposal_override(n,OID,"未生产", origin="test")[0]
    d=calculate(s)['datasets']
    assert sum(r['cost_cents']for r in d['components']if r['category'] in ('parts','packing'))==31000


def test_frozen_inputs_keep_their_own_switches():
    snap=build_snapshot(source={"tables":{}},as_of='2026-12-24',
        income_settings=dict(fin_xhs_cost_parity='1',fin_install_service_period='1',
                             fin_xhs_income_enabled='0',fin_xhs_income_from='20260101',fin_xhs_income_until='20261231'))
    assert build_snapshot(source=deepcopy(snap))['normalized']['order_rule_parameters']==snap['normalized']['order_rule_parameters']
    snap['settings'].append(dict(snap['settings'][0]))
    with pytest.raises(ValueError,match="冻结参数重复"):
        build_snapshot(source=snap)


@pytest.mark.parametrize("conflict", ["none", "duplicate", "unconfirmed", "already_linked", "same_amount", "wrong_category", "proposed", "other_order"])
def test_cancelled_return_real_reverse_freight_preserved_only_once(conflict):
    sale=parent(status='cancelled', paid_amount=D('984.67'),refund_amount=D('984.67'),
                actual_logistics=D(82 if conflict=="same_amount" else 55))
    flow1=flow('-82',id=56,account='主力号',reconciliation_type='aftersales',transaction_type='支付',remark='退回运费')
    rows=[dict(id=1,platform_order_no=OID,alipay_flow_no='t',return_pack_freight='82',
               second_inbound_confirmed='已确认')]
    links=[]
    if conflict=="duplicate":rows.append(dict(rows[0],id=2))
    if conflict=="unconfirmed": rows[0]['second_inbound_confirmed']=None
    if conflict=="already_linked": links=[dict(after_sales_id=1,alipay_flow_id=56)]
    if conflict in ("proposed", "other_order"):
        links=[dict(alipay_flow_id=56, category="return_service", accounting_target="aftersales",
                    status="proposed", allocated_amount=82,order_id=98 if conflict=="other_order" else None)]
    if conflict=="wrong_category": flow1['reconciliation_type']='factory_payment'
    n=shadow(sale,[],after_sales=rows,alipay_flows=[flow1],after_sales_payment_links=links)['normalized']
    assert not n['orders']
    returned=[c for c in n['components'] if c['id'].endswith('return_pack_freight')]
    assert len(returned)==int(conflict in ("none","proposed"))
    if returned:
        assert returned[0]['month']=='2026-11'
        alloc=[a for a in n['allocations']if a['component_id']==returned[0]['id']]
        assert len(alloc)==1 and alloc[0]['amount_cents']==8200
        assert sum(x['amount_cents']for x in n['cash_events'])==-8200
        assert not any(g['code']=='expense_allocation_required' for g in n['gaps'])
    else:
        assert any(g['code']=='inactive_return_freight_pending' for g in n['gaps'])


@pytest.mark.parametrize("state", ["exact", "void", "notes", "no_ref", "source_unpaid", "primary_later",
                                   "primary_return", "two_links", "extra", "with_invoice", "unknown", "unpriced"])
def test_factory_linked_topup_consumes_no_second_whole_product(db_session, state):
    from app.models.order import FactoryOrder
    m = "1222222222222222222"
    main = Order(**parent(order_no=m, product_name="餐桌", qty=1, paid_amount=D(3000),
                          theoretical_cost=D(1500), est_parts=D(300), wood_cost_est=D(1000)))
    sale = Order(**parent(product_name="餐桌", sku="尺寸定制", paid_amount=D(400), qty=1,
                          actual_parts=D(0), actual_cost=D(0), actual_logistics=D(0), actual_packing=D(0),
                          actual_install=D(0), est_parts=D(300), remark="补差价 "+m))
    fo = FactoryOrder(platform_order_no=OID, factory_order_no='link', factory_cost_type="same_order_topup",
                      related_primary_order_no=m, factory_bill_amount=D(0))
    ref = FactoryOrder(platform_order_no=m, factory_order_no='real', factory_cost_type="normal")
    if state == "void":
        fo.voided_at = datetime(2026,12,12)
    if state == "notes":
        sale.remark += "3"
    if state == "no_ref":
        fo.related_primary_order_no = None
    if state == "source_unpaid":
        main.status = "pending_payment"
    if state == "primary_later":
        main.order_date = date(2026,12,1)
    if state == "primary_return":
        main.refund_amount = main.paid_amount
    if state == "two_links":
        db_session.add(FactoryOrder(platform_order_no=OID, factory_order_no='conflict'))
    if state == "extra":
        sale.actual_parts = D(55)
    if state == "with_invoice":
        fo.factory_bill_amount = D(20)
    if state == "unknown":
        sale.actual_install = None
    if state == "unpriced":
        main.est_parts = None
    db_session.add_all([main,sale,fo,ref])
    db_session.flush()
    before = old._legacy_physical_cost_breakdown(sale,db_session)
    assert before["final"] == 300
    from app.models.exception import DataException
    from app.services.order_cost_service import _flag_cost_exceptions
    sale.theoretical_cost=D(300)
    alert=DataException(source_table='orders',source_pk=OID,exception_type='cost_missing_estimated',
                        severity='warning',status='open',description='成本率估算')
    db_session.add(alert)
    db_session.flush()
    _flag_cost_exceptions(db_session,[])
    assert (alert.resolved_by=='verified_primary_cost')==(state=='exact')
    assert sale.theoretical_cost==300

    after = old.physical_cost_breakdown(sale,db_session)
    if state == "exact":
        assert after["final"] == 0
        assert old.accounting_summary(db_session,main.order_date,main.order_date)["revenue"] == 3400
        assert main.est_parts == sale.est_parts == 300
        assert old.physical_cost_breakdown(main, db_session)["final"] == 1500
    else:
        assert after == before


@pytest.mark.parametrize("state", ["exact", "not_cancelled", "insufficient", "duplicate","date","qty",
                                   "pack_paid", "not_matching", "ambiguous", "no_parent","partly_refunded","disabled"])
def test_only_returned_sibling_packing_excluded(db_session,state):
    from app.models.pricing_version import PricingSkuVersion
    sku="PPS2421007090114"
    order=Order(**parent(product_name="餐桌", sku="岩板餐桌", sku_code=sku, qty=1, paid_amount=D("2852.57"),
        actual_cost=D(1350), actual_logistics=D(153), actual_install=D(75), est_parts=D('232.80'),
        est_packing=D(2050), wood_cost_est=D(1350), theoretical_cost=D('2142.80')))
    summary=OrderDetail(**child(OID,None,'4001.34',refund_amount=D("1148.77"),line_status="signed"))
    kept=OrderDetail(**child('1','岩板桌','2852.57',sku_code=sku,line_status="signed"))
    returned=OrderDetail(**child('2','定制','1148.77',sku_code='PPS2421007090198',qty=10,
                               line_status="cancelled",refund_status="退款成功",refund_amount=D("1148.77")))
    fields=dict(sku_code=sku,period_start=date(2026,6,1),period_end=date(2026,12,1),wood_cost=D(1350),
                external_parts_cost=D("232.80"),packaging_cost=D(180), logistics_cost=D(300),install_cost=D(80),
                physical_cost=D('2142.80'))
    if state == 'not_cancelled':
        returned.line_status="paid"
    if state == "insufficient":
        summary.amount += 1
    if state == "duplicate":
        # Duplicate sale with a new import ID. Identical child IDs are already rejected by SQL.
        db_session.add(OrderDetail(**child("3","岩板桌","2852.57",sku_code=sku,line_status="signed")))
    if state == "disabled":
        from app.services.settings_service import set_value
        set_value(db_session, "fin_suborder_refund_exclude_on", "0")
    if state == "date":
        fields["period_end"]=order.order_date
    if state == "qty":
        kept.qty=2
    if state == "pack_paid":
        order.actual_packing=D(2050)
    if state == "not_matching":
        kept.sku_code='PPS2421007090195'
    if state == "ambiguous":
        db_session.add(PricingSkuVersion(**dict(fields, period_start=date(2026,8,1))))
    if state == "partly_refunded":
        returned.refund_amount -= 1
    if state != "no_parent":
        db_session.add(summary)
    db_session.add_all([order,kept,returned,PricingSkuVersion(**fields)])
    db_session.flush()
    before=old._legacy_physical_cost_breakdown(order,db_session)
    assert before["final"] == D("3860.80")
    after=old.physical_cost_breakdown(order,db_session)
    if state == "exact":
        assert after["packing"] == 180 and after["final"] == D("1990.80")
        assert (after["logistics_component"], after["install_component"]) == (153,75)
        assert order.est_packing == 2050
    else:
        assert after == before


@pytest.mark.parametrize("case",["ok","qty","credit","fee","new_pack","factory","conflict","date","bad","disabled"])
@pytest.mark.parametrize("socket",[True,False])
def test_independently_confirmed_fragment(db_session,case,socket):
    from app.models.order import FactoryOrder
    from app.models.finance import PackingBill
    from app.services.legacy_order_evidence import _reviewed_fragment
    detail='2026-11-26按用户要求同步核对成本：商品成本200元（工厂单畔色0792木作），顺丰物流30元。配件本次按0计入，不代表已取得零费用采购凭据；打包、安装未查到关联账单，清除整柜预估，不新增费用。'
    sale=Order(**parent(qty=1,status='signed',actual_cost=D(200),actual_parts=D(0),est_parts=D(0),
                      actual_freight=D(30),actual_logistics=D(30),est_packing=D(200),est_install=D(150),
                      theoretical_cost=D(230),remark=detail))
    factory=FactoryOrder(platform_order_no=OID,factory_order_no='fr',qty=1,
                         factory_cost_type='normal',factory_bill_amount=D(200),payment_status='paid')
    if socket:
        sale.remark=''
        sale.actual_cost=None
        sale.actual_parts=D(110)
        sale.est_parts=D(883)
        sale.actual_freight=D(8)
        sale.actual_packing=sale.actual_install=sale.actual_logistics=D(0)
        sale.parts_override=dict(socket_addon_confirmed=True,socket_qty=2,parts_unit_cost=55,freight_per_order=8)
        factory.factory_bill_amount=None
        factory.payment_status='unpaid'
    if case=='qty': sale.qty=2
    if case=='credit': sale.refund_amount=D(1)
    if case=='fee': sale.actual_freight+=1
    if case=='new_pack': db_session.add(PackingBill(matched_order_no=OID,packing_fee=D(1)))
    if case=='factory': factory.factory_bill_amount=D(20)
    if case=='conflict': sale.actual_install=D(5)
    if case=='date': sale.order_date=None
    if case=='bad':
        if socket: sale.parts_override['parts_unit_cost']='NaN'
        else: sale.remark=detail.replace('200元','201元')
    if case=='disabled':
        if socket: sale.parts_override['socket_addon_confirmed']=False
        else: sale.remark=detail+'\n取消核定'
    db_session.add_all([sale,factory])
    db_session.flush()
    result=_reviewed_fragment(db_session,sale,dict(cap_mode='实配件分项',final=D(883 if socket else 580)))
    if case!='ok':
        assert result is None
    else:
        assert result['final']==(118 if socket else 230)
        assert result['logistics_component']==(8 if socket else 30)
        assert result['factory_wood']==(0 if socket else 200)
        assert not db_session.dirty


@pytest.mark.parametrize('case',['ok','change','word','missing','parts','new_evidence'])
def test_reviewed_zero_not_missing(case):
    from app.services.data_quality_service import _custom_parts_missing_qualifies
    o=Order(**parent(status='signed',is_custom=True,qty=1,actual_cost=D(1700),actual_packing=D(200),
                     actual_parts=D(0),est_parts=D(0),remark='2026-11-18 用户核定：木作1700元、打包200元、配件及其他0元；配件为明确零值，不再按缺成本兜底。'))
    if case=='change': o.actual_cost+=1
    if case=='word': o.remark+='\n待复核'
    if case=='missing': o.actual_parts=None
    if case=='parts': o.actual_parts=D('1')
    if case=='new_evidence': o.parts_override={'fee':1}
    assert _custom_parts_missing_qualifies(o)==(case!='ok')


@pytest.mark.parametrize("case", [
    "exact", "drawer", "no_bill", "wrong_bill", "conflicting_bill", "split", "missing_source",
    "different_tracking", "refund", "other_main", "not_paid", "different_payment", "memo_changed",
    "other_fee", "new_parts", "own_factory_fee", "socket", "lost_wood", "rebound", "pending",
])
def test_settled_supplement(db_session, case):
    from app.models.order import FactoryOrder
    from app.models.factory_recon_item import FactoryReconItem
    ref = "1222222222222222222"
    common = dict(status="signed", product_code="TABLE", tracking_no="F12345678",
                  ship_date=date(2026, 11, 11), qty=1)
    main = Order(**parent(**common, order_no=ref, paid_amount=D(3000), actual_cost=D(900),
                          est_parts=D(520), wood_cost_est=D(900), theoretical_cost=D(1420)))
    addon = Order(**parent(**common, paid_amount=D(205), theoretical_cost=D(2800), est_parts=D(240),
                           wood_cost_est=D(950), remark="追加补差价，本单无独立商品成本，成本计入主订单 "+ref))
    db_session.add_all([main, addon])
    db_session.flush()
    def factory(o, code, value, kind, primary=None):
        return FactoryOrder(factory_order_no=code, platform_order_no=o.order_no, source_order_id=o.id,
                            factory_cost_type=kind, factory_bill_amount=D(value), payment_status="paid",
                            settlement_payment_id=9, related_primary_order_no=primary)
    a = factory(main, "same-1", 900, "normal")
    b = factory(addon, "same-2", 0, "same_order_topup", ref)
    bill = FactoryReconItem(source="import", source_file_hash="a"*64, order_no=ref,
                            extra_order_no1=OID, settle_price=D(900), source_sheet="8月")
    db_session.add_all([a,b])
    if case != "no_bill":
        db_session.add(bill)
    if case == "drawer":
        addon.remark = f"定制追加：开门柜改多抽柜，成本已含在主订单{ref}的8月工厂账单，本单不重复计成本。"
    if case == "wrong_bill":
        bill.settle_price = D(901)
    if case == "conflicting_bill":
        db_session.add(FactoryReconItem(order_no=OID, settle_price=D(5)))
    if case == "split":
        db_session.flush()
        db_session.add(FactoryReconItem(parent_item_id=bill.id, settle_price=D(900)))
    if case == "missing_source":
        bill.source_file_hash = None
    if case == "different_tracking":
        addon.tracking_no = "DIFFERENT"
    if case == "refund":
        main.refund_amount = D(1)
    if case == "other_main":
        b.related_primary_order_no = OID
    if case == "not_paid":
        b.payment_status = "unpaid"
    if case == "different_payment":
        a.settlement_payment_id = 11
    if case == "memo_changed":
        addon.remark += "，另付"
    if case == "other_fee":
        addon.actual_freight = D(10)
    if case == "new_parts":
        addon.actual_parts = D(55)
    if case == "own_factory_fee":
        b.factory_bill_amount = D(2)
    if case == "socket":
        addon.seller_memo = "插座"
    if case == "lost_wood":
        main.actual_cost = None
    if case == "rebound":
        b.source_order_id = main.id
    if case == "pending":
        main.status = "pending_payment"
    db_session.flush()
    baseline = old._legacy_physical_cost_breakdown(addon, db_session, allow_regular_size=False)
    assert baseline["final"] > 0
    value = old.physical_cost_breakdown(addon, db_session, allow_regular_size=False)
    assert value["final"] == (0 if case in ("exact","drawer") else baseline["final"])
    assert addon.paid_amount == D(205) and not db_session.dirty
