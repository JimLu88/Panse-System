from datetime import date
from decimal import Decimal
from copy import deepcopy

import pytest

from app.models.marketing import PromotionFlow
from app.services.promotion_statement import card_returns, period_cost, period_values
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_engine import calculate
from app.services import reconciliation_service, roi_service


def pair():
    return [
        dict(id=1, transaction_date="2026-05-27", amount="500.00", flow_type="支出",
             sync_key="wxt:2026-05-27 17:13:41:500.00", remark="付款 流量金卡订单12345678901余额付款"),
        dict(id=2, transaction_date="2026-06-01", amount="358.22", flow_type="退余额",
             sync_key="wxt:2026-06-01 05:34:12:358.22", remark="付款退回 订单12345678901退回余额"),
    ]


@pytest.mark.parametrize("changes", [
    {"amount":"500.01","sync_key":"wxt:2026-06-01 05:34:12:500.01"},
    {"amount":"300"}, {"transaction_date":"2026-06-02"}, {"sync_key":None},
    {"remark":"付款退回 订单99999999999退回余额"}, {"flow_type":"充值"},
    {"alipay_flow_no":"external"},
    {"transaction_date":"2026-05-26","sync_key":"wxt:2026-05-26 12:00:00:358.22"},
])
def test_unsafe_card_return_preserves_charge(changes):
    rows = pair()
    rows[1].update(changes)
    assert card_returns(rows,"2026-06-30") == ({}, {2})


def test_same_order_duplicate_or_future():
    rows = pair()
    assert not card_returns(rows,"2026-05-31")[0]
    for r in rows:
        assert not card_returns(rows+[{**r, "id":3}],"2026-06-30")[0]
    rows[1].update(amount="500.00", sync_key="wxt:2026-06-01 05:34:12:500.00")
    assert card_returns(rows,"2026-06-30")[0][1]["returned_cents"] == 50000


def test_reports_spend_not_recharge(db_session):
    for r in pair():
        db_session.add(PromotionFlow(**{**r,"transaction_date":date.fromisoformat(r["transaction_date"])}))
    db_session.add(PromotionFlow(transaction_date=date(2026,6,1),flow_type="充值",amount=5000))
    db_session.flush()
    assert period_cost(db_session,None,date(2026,5,31)) == Decimal("141.78")
    assert period_cost(db_session,date(2026,6,1),None) == 0
    report=roi_service.compute(db_session)
    assert report.promotion_spend == Decimal("141.78")
    assert report.promotion_recharge == 5000
    assert period_values(db_session)[1] == 5000
    assert reconciliation_service.run_promotion(db_session,record_exceptions=False).diffs[-1].actual == Decimal("141.78")


def test_shadow_sends_separate_operands_for_original_month():
    raw = {"tables":{"promotion_flows":pair()},"settings":[]}
    original = deepcopy(raw)
    for cutoff, expected in [("2026-05-31",50000),("2026-06-01",14178)]:
        snap=build_snapshot(source=raw,as_of=cutoff,year=2026)
        result=calculate(snap)
        assert not result["datasets"]["cash_events"]
        row,=[r for r in result["formula_rows"] if r["component_id"]=="promotion:1"]
        assert row["cost_cents"] == row["actual_cents"] == expected
        calc=FormulaCalculation(None,7,prepared_fields={"foundation_13":{"核算实际分":{}}})
        inputs=calc.write_inputs(result,write=False)
        actual=[r for r in inputs["foundation_13"]["records"] if r["覆盖编号"]=="7:"+row["id"]]
        assert [r["实际分"] for r in actual] == ([50000,-35822] if cutoff=="2026-06-01" else [50000])
        assert sum(r["实际分"] for r in actual)==expected
        assert all(r["月份"]=="2026-05" for r in actual)
    assert raw==original
