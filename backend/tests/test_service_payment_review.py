from decimal import Decimal
import pytest
from app.models.finance import AlipayFlow
from app.models.exception import DataException
from app.services import smart_matching_service as sm, mixed_account_classification as mixed
from app.services.finance_review_service import register_pending
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_source import flow, make_source


def payment(**overrides):
    return AlipayFlow(**dict(dict(account='主力号', transaction_no='tx1', transaction_type='即时到账交易',
          counterparty='万师傅', amount=Decimal('-70'), remark='P2026010112345678901234567890',
          reconciliation_status='open'), **overrides))


@pytest.mark.parametrize('party',sorted(sm.SERVICE_PAYEES))
def test_plain_service_does_not_imply_first_install_or_freight(db_session, party):
    item = payment(counterparty=party)
    db_session.add(item)
    db_session.flush()
    assert mixed.classify(db_session,item)=='service_pending'
    assert sm._classify(item, sm._build_lookups(db_session))=='service_pending'
    sm.run(db_session)
    assert item.reconciliation_type=='service_pending' and item.reconciliation_status=='open'
    assert register_pending(db_session)==0
    alert,=db_session.query(DataException).filter_by(exception_type='finance_flow_review').all()
    assert alert.context['suggested_category']=='service_pending'
    assert '上门服务' in alert.description
    alert.status='resolved'
    db_session.flush()
    sm.run(db_session)
    assert alert.status=='resolved' and register_pending(db_session)==0


@pytest.mark.parametrize('kwargs,expected',[
    (dict(counterparty='德邦'), 'logistics'), (dict(remark='二次上门返修'),'aftersales'),
    (dict(remark='售后退款'),'refund'),(dict(remark='退款-原款',amount=Decimal('70')),'refund_in'),
    (dict(remark='开通软件费'),'ai_software')])
def test_preserve_other_sources(db_session,kwargs,expected):
    assert mixed.classify(db_session,payment(**kwargs))==expected


@pytest.mark.parametrize('kind',['install','aftersales','logistics','other','customer_payment'])
def test_existing_categorization_untouched(db_session,kind):
    item=payment(reconciliation_type=kind)
    db_session.add(item)
    db_session.flush()
    sm.run(db_session)
    assert item.reconciliation_type==kind


def test_new_label_no_expense_or_implicit_payment():
    src=make_source(alipay_flows=[flow(counterparty='万师傅', reconciliation_type='service_pending',
        reconciliation_status='open')])
    snap=build_snapshot(source=src,year=2026,as_of='2026-12-30')
    data=calculate(snap)['datasets']
    movement,=data['cash_treatment']
    assert movement['pending_cents']==10000 and movement['needs_review']
    assert movement['category']=='上门服务待核'
    assert not data['payments'] and not data['components']
    assert any(r['code']=='service_pending' and r['route']=='overlap' for r in data['classification_rules'])


@pytest.mark.parametrize('amount',[3000,2675])
def test_refunds_still_need_original_receipt(amount):
    from tests.test_unified_finance_wallet_refunds import assigned_packet
    src=assigned_packet(amount)
    src['tables']['alipay_flows'][0]['reconciliation_type']='service_pending'
    updated=build_snapshot(source=make_source(**src['tables']),year=2026,as_of='2026-12-30')
    updated['normalized']['master_controls']={}
    updated['account_control_evidence']=src['account_control_evidence']
    data=calculate(updated)['datasets']
    assert data['cash_treatment'][0]['cleared_cents']==amount
    assert data['cash_treatment'][0]['pending_cents']==3000-amount
    updated['account_control_evidence']={}
    assert calculate(updated)['datasets']['cash_treatment'][0]['pending_cents']==3000


@pytest.mark.parametrize("party", ["闪装家居", "深圳市闪装家居服务有限公司"])
def test_service_alias_only_routes_new_outgoing_payments(db_session, party):
    assert sm.is_service_payment(payment(counterparty=party))
    assert not sm.is_service_payment(payment(counterparty=party + "配件店"))
    assert not sm.is_service_payment(payment(counterparty=party, amount=Decimal("75")))
    assert mixed.classify(db_session, payment(counterparty=party, remark="二次上门返修")) == "aftersales"
    existing = payment(counterparty=party, reconciliation_type="logistics")
    db_session.add(existing)
    db_session.flush()
    sm.run(db_session)
    assert existing.reconciliation_type == "logistics"
    assert existing.reconciliation_status == "open"
