"""Historical full-funding replaces only verified order fees in shadow finance."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from app.services import unified_finance_parameters as mp
from app.services import unified_finance_source as us
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_source import make_source, order
from tests.test_unified_finance_formula_extensions import calculation, build_extension_rows, expected_extension_values
from tests.test_unified_finance_parameters import setting

PRIMARY = dict(start_date="2026-12-01", end_date="2026-12-31", estimate_rate="0.1")


def proof():
    scope = dict(documents=["a"*64], fee_screen_sha256="b"*64,
                 verified_intervals=[["2026-06-04", "2026-06-30"], ["2026-10-01", "2026-10-15"]],
                 orders={"O1": dict(payment_day="2026-06-04",
                                     lines=[["order_settlements:3", "2026-06-30", 12000, 0],
                                            ["order_settlements:4", "2026-07-10", 0, 2000]])})
    return dict(scope=scope, digest=mp.cost.digest(scope))


def original():
    return [setting(k, str(t), v) for k, t, v in zip(mp.WINDOW, [20261201, 20261231, 10],
                                                  [20261201, 20261231, 100000])]


def migrate(p):
    rows = original()
    spec = {"shape": mp.shape(rows)}
    plan = mp.plan_coupon_history(rows, spec, p)
    assert plan["verified_spec"] is None and len(plan["append"]) == 4
    for i, r in enumerate(plan["append"]):
        assert mp.plan_coupon_history(rows, spec, p)["append"] == plan["append"][i:]
        rows.append({**r, "生效值": int(r["设置"])})
    upgraded = mp.plan_coupon_history(rows, spec, p)
    assert not upgraded["append"]
    assert mp.plan_coupon_history(rows, upgraded["verified_spec"], p) == upgraded
    return mp.coupon_history({r["规则"]: r for r in rows}, upgraded["verified_spec"], PRIMARY)


@pytest.mark.parametrize("failure", ["start", "overlap", "invalid", "same", "duplicate", "digest", "fee", "day"])
def test_master_fails_closed(failure):
    p = proof()
    s = p["scope"]
    f = s["orders"]["O1"]
    if failure == "start":
        f["payment_day"] = "2026-06-03"
    elif failure == "overlap":
        s["verified_intervals"][1][1] = "2026-12-02"
    elif failure == "invalid":
        s["verified_intervals"][1][0] = "2026-10-20"
    elif failure == "same":
        s["verified_intervals"][1][0] = "2026-06-30"
    elif failure == "duplicate":
        f["lines"].append(f["lines"][0])
    elif failure == "day":
        f["lines"][0][1] = "2026-06-03"
    elif failure == "fee":
        f["lines"][0][-1] = 1
    else:
        s["documents"] = ["c"*64]
    if failure != "digest":
        p["digest"] = mp.cost.digest(s)
    with pytest.raises(ValueError):
        migrate(p)


def raw():
    def row(i, amount, memo, day="2026-06-30"):
        return dict(id=i, order_no="O1", source="alipay", pay_no=str(i), settle_time=day,
                    entry_type="交易付款" if i == 1 else "交易分账", description=memo,
                    income=str(max(0, amount)), expense=str(max(0, -amount)))
    return make_source(orders=[order(order_date="2026-06-03", platform="淘宝")],
                       order_settlements=[row(1, 1000, "货款收款"), row(2, -6, "软件服务费"),
                                          row(3, -120, "消费券"), row(4, 20, "消费券退回", "2026-07-10")])


def trial(src):
    historical = migrate(proof())
    original_apply = us._Normalizer.apply_coupon_history

    def apply(self, statements):
        with patch.object(self, "master", historical):
            original_apply(self, statements)

    with patch.object(us._Normalizer, "apply_coupon_history", apply):
        return us.build_snapshot(source=src)


@pytest.mark.parametrize("zero", [True, False])
def test_only_signed_statement_rows_replace_advance_without_changing_reserve_or_cash(zero):
    src = raw()
    if zero:
        src["tables"]["orders"][0].update(platform_fee="0", platform_field_state={"platform_fee_basis": "confirmed_amount"})
    before = calculate(us.build_snapshot(source=src))
    sn = trial(src)
    result = calculate(sn)
    ds = result["datasets"]
    assert mp.coupon_history({}, {}, PRIMARY) == {}
    assert all(r["category"] == "订单代垫" for r in before["datasets"]["coupon_clearing"])
    assert ds["cash_events"] == before["datasets"]["cash_events"]
    assert ds["refunds"] == before["datasets"]["refunds"]
    actual, = [r for r in ds["components"] if r["category"] == "platform"]
    assert actual["cost_cents"] == actual["actual_cents"] == 10600
    assert actual["estimate_cents"] == next(r["estimate_cents"] for r in before["datasets"]["components"]
                                            if r["category"] == "platform")
    calc = calculation()
    clearing = build_extension_rows(calc, result, sn)["calculation_14"]
    assert [r["原件付款日"] for r in clearing] == [20260604, 20260604]
    exp = expected_extension_values(calc, result)["calculation_14"]
    assert sorted(r["历史全资核对分"] for r in exp.values()) == [-2000, 12000]
    lines = calc.write_inputs(result, write=False)["foundation_13"]["records"]
    assert sorted(r["实际分"] for r in lines) == [-2000, 600, 12000]
    assert len({r["覆盖编号"] for r in lines}) == 1
    bad = deepcopy(result)
    span, = [r for r in bad["formula_rows"] if r.get("fee_operands")]
    span["fee_operands"][0][1] += 1
    with pytest.raises(ValueError):
        calc.write_inputs(bad, write=False)


@pytest.mark.parametrize("issue", ["missing_order", "extra_refund", "prior", "source", "missing_payment", "unknown", "amount"])
def test_new_facts_require_only_this_order_to_be_rechecked(issue):
    src = raw()
    rows = src["tables"]["order_settlements"]
    if issue == "missing_order":
        src["tables"]["orders"].clear()
    elif issue == "extra_refund":
        rows.append(dict(rows[-1], id=6, pay_no="6"))
    elif issue == "prior":
        src["tables"]["orders"][0].update(platform_fee="50", platform_field_state={"platform_fee_basis": "confirmed_amount"})
    elif issue == "source":
        rows[2]["source"] = "agent"
    elif issue == "missing_payment":
        rows.pop(0)
    elif issue == "unknown":
        rows[2]["expense"] = None
    else:
        rows[2]["expense"] = "125"
    sn = trial(src)
    assert any(i["code"] == "coupon_history_stale" and i["blocking"] for i in sn["normalized"]["gaps"])
    assert not any(i.get("history") for i in calculate(sn)["datasets"]["coupon_clearing"])
