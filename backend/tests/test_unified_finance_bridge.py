from copy import deepcopy
import pytest
from app.services import unified_finance_bridge as b
from app.services.unified_finance_parameters import returned_rows
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_income_policy import parse_policy


def trial(on=True, real=False, day='2026-11-01', paid=None, refund='0'):
    settings=parse_policy({"小红书收入计入利润":"计入" if real else "暂不计入","小红书生效日":"2026-01-01","小红书截止日":"2026-12-31"})
    settings["fin_xhs_cost_parity"]=str(int(on))
    order=dict(id=1,order_no='X',platform='小红书',order_date=day,paid_amount=paid,
               status='paid',qty=1,wood_cost_est='1400',est_install='80',est_logistics='280',
               est_packing='170',est_parts='240',refund_amount=refund)
    raw={"observed_at":"2026-12-12T08:00:00+08:00","tables":{"orders":[order],"alipay_flows":[]}}
    s=build_snapshot(source=raw,year=2026,income_settings=settings)
    return s,calculate(s)["datasets"]


@pytest.mark.parametrize('paid,refund',[(None,'0'),('2847','0'),('2847','847')])
def test_no_fictitious_cash(paid,refund):
    _, ds=trial(paid=paid,refund=refund)
    _, old=trial(False,paid=paid,refund=refund)
    for k in ('accounts','cash_events','receivables','components','payments'):
        assert ds[k]==old[k]
    row=ds['orders'][0]
    assert row['profit_cents']==0 and row['revenue_cents']==row['cost_cents']>0
    assert row['receipt_gross_cents']==(284700 if paid else None)
    assert ds['months'][10]['profit_cents']==old['months'][10]['profit_cents']+row['cost_cents']


def test_parity_missing_cost_not_free():
    s,_=trial()
    s['normalized']['components']=[]
    result=calculate(s)['datasets']
    assert result['orders'][0]['revenue_cents'] is None
    assert result['months'][10]['profit_cents'] is None


def test_real_precedes_parity_and_cutoff():
    assert trial(real=True,paid='2847')[1]['orders'][0]['revenue_cents']==284700
    assert trial(day='2025-12-31',paid='2847')[1]['orders'][0]['revenue_cents']==284700


def data():
    def line(i,n,k='unclassified'):
        return dict(id=str(i),amount_cents=n,account_id='account:A',date='2026-03-02',kind=k)
    return dict(months=[dict(month='2026-03',profit_cents=2100),dict(month='2026-04',profit_cents=None)],
                cash_events=[line(1,3000),line(2,-450),line(3,-10000,'internal_transfer')])


def test_one_sided_transfer_and_unknown_period():
    a,z=b.reconcile(data())
    assert a['movement_cents']==-7450 and a['external_candidate_cents']==2550
    assert a['timing_difference_cents']==450 and a['transfer_net_cents']==-10000
    assert '待核' in a['treatment']
    assert z['movement_cents'] is z['timing_difference_cents'] is None


@pytest.mark.parametrize('bad',[True,None,1.1])
def test_unknown_amount_not_zero(bad):
    d=data()
    d['cash_events'][0]['amount_cents']=bad
    with pytest.raises(ValueError):
        b.reconcile(d)


def test_repeated_id():
    d=data()
    d['cash_events']+=d['cash_events'][:1]
    with pytest.raises(ValueError):
        b.reconcile(d)


def test_received_cashflow_fails_closed():
    class Batch:
        source_manifest={'counts':{'cashflow':1},'feishu_cash_contract':1}
        verification={}
    from app.api.unified_finance import _checked_amounts
    from fastapi import HTTPException
    Batch.source_manifest['requires_feishu_amounts']=True
    with pytest.raises(HTTPException) as e:
        _checked_amounts(None,Batch(),'cashflow')
    assert e.value.status_code==409


@pytest.mark.parametrize('wrong',[None,True,1.0,2])
def test_wrong_cash_readback_blocked(wrong):
    ds={'cash_events':[{'id':'a','amount_cents':1}]}
    obs={b.LEDGER:{'current:a':{'有符号分':wrong}}}
    with pytest.raises(ValueError):
        b.readback(obs,ds,'current')


def test_per_account_evidence_controls_no_zero():
    ds=data()
    ds['account_controls']=[dict(month='2026-03',account='A',verification_status='in_progress')]
    assert '待核' in b.reconcile(ds)[0]['treatment']
