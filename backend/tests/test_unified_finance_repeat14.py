"""Cross-page consistency, real readback format, and rejection of partial results."""
from copy import deepcopy
from datetime import datetime

import pytest
from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceRow
from app.services import unified_finance_parameters as mp
from tests.test_unified_finance_api import workspace, get_result


def evidence():
    months = [{"id": m, "month": m, **{k: 0 for k in mp.MONTH.values()}}
              for m in ("2025-12", "2026-01", "2026-02")]
    months[-1]["profit_cents"] = None
    result = {"datasets": {"months": months[1:], "historical_months": months,
              "orders": [], "coupon_clearing": [
                  {"id":"bill","category":"平台返款待归单","month":"2026-01",
                   "coupon_clearing_cents":0,"platform_credit_cents":2500,"merchant_cents":0}]}}
    monthly = {"current:"+r["id"]:{k:r[c] for k,c in mp.MONTH.items()} for r in months}
    periods = {"current:"+a+"~"+b:{"覆盖月数":len(rows),**{
        k:sum(r[c] for r in rows) if all(r[c] is not None for r in rows) else None
        for k,c in mp.MONTH.items()}} for a,b,rows in mp.month_ranges(months)}
    return result, {"calculation_02":{}, "calculation_03":deepcopy(monthly),"calculation_04":monthly,
                    "calculation_14":{"current:bill":{"待清算分":0,"商家实扣分":0,"未归单返款分":2500}},
                    "calculation_15":periods}


def bound(workspace, change=None):
    result, observed = evidence()
    bid = workspace.seed(datasets=result["datasets"])
    data = mp.readback_amounts(observed,result,"current")
    if change:
        change(data)
    with Session(workspace.shadow) as db:
        b = db.get(UnifiedFinanceBatch,bid)
        b.source_manifest = dict(b.source_manifest,requires_feishu_amounts=True)
        b.verified_at = datetime.now()
        b.verification = {"feishu_amounts_hash": mp.persist_amounts(db,b,data),
                          "state":"financial_blocked"}
        db.commit()
    return bid


def test_intervals_include_all_years_and_never_sum_overlapping_periods(workspace):
    bid=bound(workspace)
    res=get_result(workspace,bid,'calculation_15',limit=1).json()
    assert res['dataset']=='ranges' and res['total']==4 and not res['totals']
    assert res['rows'][0]['id']=='2025-12~2025-12'
    assert get_result(workspace,bid,'calculation_15',year=2026).json()['total']==3
    res=get_result(workspace,bid,'calculation_15',from_month='2026-01',to_month='2026-02').json()
    assert res['total']==1 and res['rows'][0]['month_count']==2
    assert res['rows'][0]['profit_cents'] is None
    assert get_result(workspace,bid,year=2025).json()['missing_months']==[f'2025-{n:02}' for n in range(1,12)]
    assert get_result(workspace,bid,'calculation_14').json()['rows'][0]['platform_credit_cents']==2500


@pytest.mark.parametrize("change",[
    lambda t:t["calculation_03"].update({"other:2026-02":{}}),
    lambda t:t["calculation_03"]["current:2026-01"].update(利润分=False),
    lambda t:t["calculation_15"]["current:2026-01~2026-01"].update(覆盖月数=True),
    lambda t:t["calculation_15"]["current:2026-01~2026-01"].update(收入分=False),
    lambda t:t.pop("calculation_15"),
    lambda t:t.pop("calculation_14"),
])
def test_reject_extra_labels_boolean_cells_and_missing_projection(change):
    result,obs=evidence()
    change(obs)
    with pytest.raises(ValueError):
        mp.readback_amounts(obs,result,'current')


@pytest.mark.parametrize('key,mutate',[
    ('calculation_15',lambda d:d["ranges"].pop('2025-12~2025-12')),
    ('calculation_15',lambda d:d['ranges']['2026-01~2026-02'].update(cost_cents=100)),
    ('reports_monthly',lambda d:d['months']['2026-01'].pop('cost_cents')),
    ('reports_monthly',lambda d:d.pop('ranges')),
    ('calculation_14',lambda d:d.pop('coupon_clearing')),
    ('calculation_14',lambda d:d['coupon_clearing']['bill'].update(merchant_cents=False)),
])
def test_no_fallback_when_sealed_projection_is_incomplete(workspace,key,mutate):
    bid=bound(workspace,mutate)
    assert get_result(workspace,bid,key).status_code==409


@pytest.mark.parametrize("mutation",["remove","edit"])
def test_result_list_checks_even_rows_outside_visible_page(workspace,mutation):
    bid=workspace.seed(datasets={'cash_treatment':[{"id":str(i),"amount_cents":5}for i in range(2)]})
    with Session(workspace.shadow) as db:
        row=db.query(UnifiedFinanceRow).filter_by(batch_id=bid,table_key='cash_treatment',row_id='1').one()
        if mutation=='edit':
            row.payload=dict(row.payload,amount_cents=9)
        else:
            db.delete(row)
        db.commit()
    assert get_result(workspace,bid,'foundation_02',limit=1).status_code==409


def test_date_filter_does_not_repeat_undated_flows(workspace):
    rows=[{"id":"a","date":"2026-01-01"},{"id":"b"},{"id":"c","date":"2026-13-01"}]
    bid=workspace.seed(datasets={'cash_treatment':rows})
    assert get_result(workspace,bid,'foundation_02').json()['total']==3
    assert get_result(workspace,bid,'foundation_02',from_month='2026-01').json()['total']==1
    assert get_result(workspace,bid,'foundation_02',to_month='2026-02').json()['total']==1


@pytest.mark.parametrize("month",["2026-00","2026-13","2026-1","2026-02-01"])
def test_no_silent_skip_or_bad_interval(month):
    with pytest.raises(ValueError):
        list(mp.month_ranges([{"month":month}]))
