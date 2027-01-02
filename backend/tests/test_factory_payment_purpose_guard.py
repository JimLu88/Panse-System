"""同一工厂收取多种费用，不能用供应商别名抹掉用途或重复核销。"""
from datetime import datetime
from decimal import Decimal

import pytest

from app.models.factory_settlement import FactorySupplierAlias
from app.models.finance import AlipayFlow
from app.services import factory_settlement_service as fss


@pytest.mark.parametrize("kind,note", [
    ("logistics", "挚乐4月运费"),
    ("logistics", "壹米滴答7月"),
    ("logistics", "7月已付清"),
    ("packing_payment", "5月打包费用"),
    ("packing", "6月包装费结清"),
    ("sample_development", "26年床样品尾款"),
    ("parts", "五金配件"),
    ("internal_transfer", "6月结清"),
    ("salary", "工资"),
    (None, "3月运费已结清"),
    ("customer_payment", "4月打包费"),
    ("pending_review", "壹米滴答8月结算"),
    ("boguan_payment", "样品尾款"),
    ("pending_review", "9月多层板18*3 9*6"),
    ("pending_review", "9月板材结清"),
    ("customer_payment", "柜子美容"),
    ("other", "转账"),
    (None, "10月打包泡面10套"),
    (None, "10月家具维修已付清"),
    (None, ""),
])
def test_supplier_alias_does_not_own_every_charge(db_session, kind, note):
    db_session.add(FactorySupplierAlias(supplier="木作", alias="工厂甲"))
    f = AlipayFlow(account="主力号", transaction_no="ABC", counterparty="工厂甲",
                   amount=Decimal("-500"), transaction_time=datetime(2026, 11, 12),
                   reconciliation_type=kind, remark=note)
    db_session.add(f)
    db_session.flush()
    for _ in range(2):
        assert fss.route_alipay_settlements(db_session) == {
            "flagged": 0, "flipped": 0, "settled_months": []}
        assert f.reconciliation_type == kind


@pytest.mark.parametrize("note", ["10月货款定金结算", "10月货款定金已付清"])
def test_settled_deposit_is_not_a_settled_month(note):
    assert fss.parse_settlement_remark(note, year=2026)["action"] == "fee"


@pytest.mark.parametrize("note", ["5月货款定金", "6月货款结清含打包费", "6月货款未付清",
                                   "5月已付清", "四月已结清"])
def test_goods_classification_kept(db_session, note):
    db_session.add(FactorySupplierAlias(supplier="木作", alias="工厂甲"))
    f = AlipayFlow(account="主力号", transaction_no="DEF", counterparty="工厂甲",
                   amount=Decimal("-500"), transaction_time=datetime(2026, 11, 12),
                   reconciliation_type="customer_payment", remark=note)
    db_session.add(f)
    db_session.flush()
    assert fss.route_alipay_settlements(db_session)["flagged"] == 1
    assert f.reconciliation_type == "factory_payment"
    assert not fss.route_alipay_settlements(db_session)["flagged"]
