from decimal import Decimal

import pytest

from app.models.exception import DataException
from app.models.marketing import AfterSales
from app.services import aftersales_payment_link_service as links
from app.services import alipay_flow_router_service as router
from app.services import customer_refund_remark as refunds
from app.services import smart_matching_service as sm
from app.services.unified_finance_classification import freight_purpose
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from tests.test_aftersales_payment_linkage import _order
from tests.test_service_payment_review import payment
from tests.test_unified_finance_source import flow, make_source

NO = '3316520247104008964'


@pytest.mark.parametrize('text,merchant,code', [
    ('退货运费补差价', '承运人', 'freight_review'),
    ('转账到银行卡-韵达封边木皮退货', '承运人', 'freight_review'),
    ('快递补差价', '承运人', 'freight_review'),
    ('运单费用 1234\n【手机账单备注】客户退货', '承运人', 'freight_review'),
    ('淘宝退货-寄件费_1234', '承运人', 'freight_review'),
    ('退款和退货运费', '收款人', 'freight_review'),
    ('用户充值了100元；第三方退货平台充值', '第三方', 'freight_topup'),
    ('用户充值了100元；床退货运费', '速联物流管理', 'freight_topup'),
    ('用户充值了100元', '速联物流管理', 'freight_topup')])
def test_keep_unallocated_freight_out_of_automatic_refund(db_session, text, merchant, code):
    db = db_session
    _order(db, NO, '客户')
    f = payment(remark=text+' '+NO, counterparty=merchant, related_order_no=NO,
                platform_order_no=NO, amount=Decimal('-100'))
    db.add(f)
    db.flush()
    assert refunds.resolve(f).order_no is None
    assert sm._classify(f, sm._build_lookups(db)) == code
    assert not router.create_purchases_from_unclassified(db)
    for _ in range(2):
        sm.run(db)
        assert f.reconciliation_type == code and f.reconciliation_status == 'open'
        assert not links.persist_scan(db,auto_confirm_safe=True)['created']
        assert not router.create_aftersales_from_flows(db)
        assert not db.query(AfterSales).count()
    alert, = db.query(DataException).filter_by(exception_type='finance_flow_review').all()
    assert alert.context['suggested_category'] == code
    assert alert.status == 'open'


@pytest.mark.parametrize('code,keyword', [('freight_review','运费归属待核'), ('freight_topup','物流充值待核')])
def test_freight_source_classification_and_reconciliation_are_separate(code,keyword):
    src = make_source(alipay_flows=[flow(reconciliation_type=code, reconciliation_status='open')])
    result = calculate(build_snapshot(source=src,year=2026,as_of='2026-12-30'))['datasets']
    movement, = result['cash_treatment']
    assert movement['category'] == keyword and movement['needs_review']
    assert movement['pending_cents'] == 10000 and not movement['allocated_cents']
    assert not result['payments'] and not result['components']
    assert any(r['code']==code and r['route']=='overlap' for r in result['classification_rules'])


@pytest.mark.parametrize('text',['客户退货退款','差价补偿','消费者体验提升计划服务费','运费险','退货宝','万相台充值'])
def test_non_freight(text):
    assert freight_purpose(text) is None


@pytest.mark.parametrize('kind',['refund','aftersales','logistics'])
def test_no_rewrite_of_prior_decisions(db_session,kind):
    f=payment(remark='快递补差价',reconciliation_type=kind,reconciliation_status='matched')
    db_session.add(f)
    db_session.flush()
    sm.run(db_session)
    assert f.reconciliation_type==kind and f.reconciliation_status=='matched'


def test_keep_actual_platform_refunds_and_incoming_cash_separate():
    assert refunds.expense_category(payment(remark='退货运费',transaction_type='交易退款'))=='refund'
    assert refunds.freight_review(payment(remark='退货运费',amount=Decimal('10'))) is None


@pytest.mark.parametrize('original', ['pending_review', 'freight_topup', 'freight_review'])
@pytest.mark.parametrize('amount', [3000,1200])
def test_refund_clears_only_the_returned_amount(original, amount):
    from tests.test_unified_finance_wallet_refunds import assigned_packet
    from tests.test_unified_finance_formula_extensions import calculation
    from copy import deepcopy
    snap=assigned_packet(amount, suffix='1'*37)
    debit, credit=snap['tables']['alipay_flows']
    debit.update(remark='用户充值了30元',counterparty='速联物流管理',reconciliation_type=original)
    credit.update(remark='退款-用户充值了30元',counterparty='速联物流管理')
    def make(rows):
        packet=build_snapshot(source={'tables':rows,'settings':[]},year=2026,as_of='2026-12-30')
        packet['normalized']['master_controls']={}
        packet['account_control_evidence']=snap['account_control_evidence']
        return calculate(packet)
    result=make(snap['tables'])
    data=result['datasets']
    pay,back=data['cash_treatment']
    assert pay['cleared_cents']==amount and pay['pending_cents']==3000-amount
    assert back['category']=='收到退款' and not data['components']
    assert sum(r['amount_cents'] for r in data['cash_ledger'])==amount-3000
    assert calculation().write_inputs(result,write=False)
    damaged=deepcopy(snap['tables'])
    damaged['alipay_flows'][1]['related_order_no']='different'
    assert not make(damaged)['datasets']['payments']


@pytest.mark.parametrize('description,expected', [
    ('卖家延迟发货赔付红包','延期赔付预算待核'),
    ('淘宝缺货赔付红包','缺货赔付预算待核'),
    ('淘宝缺货赔付红包-卖家延迟发货赔付红包','商家红包预算待核'),
    ('其他','商家红包预算待核')])
def test_voucher_source_label_does_not_add_payment(description,expected):
    src=make_source(alipay_flows=[flow(account='企业号',reconciliation_type='aftersales',
        remark='商家权益红包-预算追加-'+description)])
    ds=calculate(build_snapshot(source=src,year=2026,as_of='2026-12-30'))['datasets']
    row,=ds['components']
    assert row['category']==expected and row['cost_cents']==10000
    budget,=ds['budgets']
    assert budget['used_cents']==0 and budget['reserve_cents']==10000
    assert not ds['payments'] and len(ds['cash_events'])==1
