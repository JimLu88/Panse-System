from datetime import datetime
from decimal import Decimal

import pytest

from app.models.finance import AlipayFlow
from app.services.alipay_import import import_alipay_csv

H = "交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注"
T = '2026112600000000000000000021'
ROW = f"2026-11-26 18:00:00,生活服务,服务商,,维修,支出,67.99,账户余额,交易成功,{T},shop,备注"
WEB = "交易号,商家订单号,交易创建时间,类型,交易对方,商品名称,金额（元）,收/支,交易状态,备注,资金状态"
W = f"{T},shop,2026-11-26 18:00:00,即时到账交易,服务商,维修,67.99,支出,交易成功,,已支出"


def pay(db, lines, header=H, account='主力号'):
    return import_alipay_csv(db, header+'\n'+'\n'.join(lines), account=account, commit=False)


@pytest.mark.parametrize('reverse', [True, False])
def test_mobile_web_both_orders(db_session, reverse):
    a,b = [(H,ROW),(WEB,W)][::(-1 if reverse else 1)]
    assert pay(db_session,[a[1]],a[0]).inserted == 1
    old = db_session.query(AlipayFlow).one()
    original = (old.remark,old.transaction_type,old.amount)
    rep = pay(db_session,[b[1]],b[0])
    assert not rep.errors and rep.skipped_duplicate == 1 and not rep.inserted
    assert db_session.query(AlipayFlow).count() == 1
    assert original == (old.remark,old.transaction_type,old.amount)
    assert pay(db_session,[ROW],account='其他个人号').inserted == 1


@pytest.mark.parametrize('change', [('67.99','67.98'),('支出','收入'),('shop','other')])
def test_conflicts_stop_before_first_insert(db_session, change):
    pay(db_session,[W],WEB)
    report = pay(db_session,[ROW.replace(T,T+'2'),ROW.replace(*change)])
    assert report.errors and not report.inserted
    assert db_session.query(AlipayFlow).count() == 1


@pytest.mark.parametrize('change', [('交易成功','交易关闭'),('支出','不计收支'),
    ('交易成功','已申请代付'),('交易成功','退款成功'),('67.99','NaN'),('67.99','')])
def test_unclear_mobile_rows_no_positive_fallback(db_session, change):
    report = pay(db_session,[ROW.replace(T,T+'2'),ROW.replace(*change)])
    assert report.errors and not db_session.query(AlipayFlow).count()


def test_legacy_and_unflushed(db_session):
    db_session.add(AlipayFlow(account='主力号',transaction_no=T,amount=Decimal('-67.99'),
        transaction_type='手机账单支出',transaction_time=datetime(2026,11,26,18),related_order_no='shop'))
    with db_session.no_autoflush:
        rep=pay(db_session,[ROW])
    assert not rep.errors and rep.skipped_duplicate == 1 and not rep.inserted
    assert db_session.query(AlipayFlow).count()==1


def test_same_upload_distinguishes_conflict_and_exact_repeat(db_session):
    assert pay(db_session,[ROW,ROW.replace('67.99','33.00')]).errors
    assert not db_session.query(AlipayFlow).count()
    report=pay(db_session,[ROW,ROW])
    assert report.inserted==report.skipped_duplicate==1
