from datetime import date, datetime
from types import SimpleNamespace

import pytest
from app.models.finance import AlipayFlow
from app.models.marketing import PromotionFlow
from app.services.alipay_flow_router_service import match_promotion_flows
from app.services.data_quality_service import scan_promotion_recharge_unmatched
from app.services.exception_recheck_service import _check_promotion_recharge_unmatched
from app.services.promotion_payment_evidence import review
from app.services.reconciliation_service import run_promotion

TX = '2026051812345678901234567890'


def seed(db, **fields):
    f = dict(transaction_no=TX, transaction_time=datetime(2026, 5, 18, 23, 25),
             remark='万相台无界版扫码充值', amount=-5000, reconciliation_type='promotion',
             transaction_type='日用百货', account='主力号', counterparty='杭州阿里妈妈软件服务有限公司')
    db.add(AlipayFlow(**{**f, **fields}))
    db.flush()


def deposit(db, no=None, kind='充值'):
    r = PromotionFlow(transaction_date=date(2026, 5, 18), flow_type=kind,
                      remark='支付宝在线充值', amount=5000, alipay_flow_no=no)
    db.add(r)
    db.flush()
    return r


@pytest.mark.parametrize('bad', [
    dict(transaction_time=None), dict(amount=5000), dict(amount=-4999),
    dict(transaction_no='2026051712345678901234567890'), dict(counterparty='工厂'),
    dict(reconciliation_type='internal_transfer'), dict(reconciliation_status='ignored'),
    dict(remark='万相台充值退款'), dict(remark='货款'), dict(remark='万相台充值 交易关闭'),
    dict(transaction_time=datetime(2026, 5, 19, 10))])
def test_unsupported_payment_does_not_clear(db_session, bad):
    seed(db_session, **bad)
    r = deposit(db_session)
    assert match_promotion_flows(db_session) == 0
    r.alipay_flow_no = TX
    db_session.flush()
    assert scan_promotion_recharge_unmatched(db_session) == 1
    assert _check_promotion_recharge_unmatched(db_session, SimpleNamespace(source_pk=str(r.id)))
    d = run_promotion(db_session, record_exceptions=False).diffs[0]
    assert d.actual == 0 and d.severity != 'ok'


def test_old_duplicated_link_is_not_replaced_or_accepted(db_session):
    seed(db_session)
    a, b = deposit(db_session, TX), deposit(db_session, TX)
    assert scan_promotion_recharge_unmatched(db_session) == 2
    assert a.alipay_flow_no == b.alipay_flow_no == TX
    assert not any(c.verified for c in review(db_session).values())


def test_no_number_does_not_mean_any_free_debit(db_session):
    seed(db_session)
    seed(db_session, transaction_no=TX + '1')
    r = deposit(db_session)
    assert scan_promotion_recharge_unmatched(db_session) == 1
    assert not r.alipay_flow_no


def test_cross_midnight_phone_time_and_idempotence(db_session):
    seed(db_session, transaction_time=datetime(2026, 5, 19, 7, 25))
    r = deposit(db_session)
    d = deposit(db_session, kind='支出')
    assert match_promotion_flows(db_session) == 1
    assert match_promotion_flows(db_session) == 0
    assert scan_promotion_recharge_unmatched(db_session) == 0
    assert r.alipay_flow_no == TX and not d.alipay_flow_no
    assert _check_promotion_recharge_unmatched(db_session, SimpleNamespace(source_pk=str(r.id))) is None


def test_unimported_number_and_other_claims_are_not_proof(db_session):
    r = deposit(db_session, TX)
    assert not review(db_session)[r.id].verified
    seed(db_session)
    deposit(db_session, TX, kind='支出')
    assert not review(db_session)[r.id].verified


def test_balance_return_not_matched_to_customer_refund(db_session):
    r = deposit(db_session)
    r.remark = '付款退回 退回余额'
    seed(db_session, transaction_type='退款', amount=5000, remark='客户退款', counterparty='客户')
    assert scan_promotion_recharge_unmatched(db_session) == 0
    assert r.flow_type == '退余额' and not r.alipay_flow_no
