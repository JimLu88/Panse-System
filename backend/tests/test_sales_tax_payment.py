from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.models.order import Order
from app.services import cash_flow_service as cf
from app.services.sales_tax_payment import capture, period
from app.services.unified_finance_source import snapshot_from_session, build_snapshot
from app.services.unified_finance_engine import calculate


@pytest.mark.parametrize('text', ['第三季度税','第三季度税费补缴','二季度税','缴税(费)','7月开票税滞纳金',
    '7月开票税退款','预缴7月开票税','7月开票税/8月开票税','2027年7月开票税','第四季度无票税','7至9月开票税'])
def test_no_guess(text):
    assert period(text, '2026-10-17') is None


def seed(db):
    row = AlipayFlow(id=88, transaction_no='original', account='主力号', transaction_type='付款',
        transaction_time=datetime(2026,10,17,12), amount=Decimal('-25'), reconciliation_type='tax',
        reconciliation_status='open', remark='第三季度税', counterparty='agency')
    proof = dict(quarter=3, year=2026, kind='sales_tax', confirmed_by='user', amount_cents=2500,
                 exception_id=33, flow_id=88, statement_digest='a'*64, source_sha256='b'*64)
    alert = DataException(id=33, exception_type='finance_flow_review', status='resolved',
        source_table='alipay_flows', source_pk='88', description='税款', context=dict(
        transaction_no='original', remark=row.remark, sales_tax_confirmation_v1=proof,
        sales_tax_wallet_v1=dict(**proof, paid_on='2026-10-17', period='2026-Q3', channel='账户余额'),
        phone_statement_20261203=dict(flow_id=88, amount='-25', transaction_no='original',
            phone_status='交易成功', phone_direction='支出', row_sha256='a'*64, source_sha256='b'*64)))
    order = Order(order_no='O1', platform='淘宝', status='signed', order_date=date(2026,8,1),
        paid_amount=Decimal('1000'), refund_amount=Decimal('0'), is_refill=False, is_historical=False,
        qty=1, wood_cost_est=200, est_parts=20, est_packing=50, est_logistics=100, est_install=80)
    db.add_all([row, alert, order])
    db.commit()
    return row, alert


def test_real_session_and_replay(db_session):
    db = db_session
    row, alert = seed(db)
    src = snapshot_from_session(db)
    assert src['verified_tax_evidence']['88']['period']=='2026-Q3'
    snap = build_snapshot(source=src, as_of='2026-12-30',year=2026)
    copy = build_snapshot(source=snap)
    assert snap['financial_source_version']==copy['financial_source_version']
    assert snap['normalized']==copy['normalized']
    out = calculate(snap)['datasets']
    entry = next(c for c in out['cash_treatment'] if c['id']=='alipay:88')
    assert (entry['cleared_cents'], entry['pending_cents']) == (2000,500)
    assert next(c for c in out['components'] if c['category']=='tax')['estimate_cents']==2000
    alert.status='open'
    db.commit()
    edited=build_snapshot(source=snapshot_from_session(db),as_of='2026-12-30',year=2026)
    assert snap['financial_source_version']!=edited['financial_source_version']
    assert not any(c.get('deduplication_confirmed') for c in edited['normalized']['period_expense_candidates'])


@pytest.mark.parametrize('conflict',['amount','duplicate','bound','refund','phone','period','remark','linked','open'])
def test_conflict(db_session, conflict):
    db=db_session
    row, alert=seed(db)
    assert capture(db)['88']
    if conflict=='amount':
        row.amount=-24
    elif conflict=='bound':
        row.related_order_no='O1'
    elif conflict=='linked':
        db.query(Order).one().alipay_flow_no='original'
    elif conflict=='remark':
        row.remark='所得税'
    elif conflict=='open':
        alert.status='open'
    elif conflict=='period':
        alert.context={**alert.context, 'sales_tax_confirmation_v1':{**alert.context['sales_tax_confirmation_v1'],'quarter':2}}
    elif conflict=='phone':
        alert.context={**alert.context,'phone_statement_20261203':{}}
    else:
        db.add(AlipayFlow(account='企业号',transaction_no='other' if conflict=='refund' else 'original',
                          amount=25,counterparty='agency' if conflict=='refund' else 'different'))
    db.commit()
    assert capture(db)=={'88':False}


@pytest.mark.parametrize('cutoff,paid,total',[(16,False,20),(17,False,20),(18,False,0),(18,True,0)])
def test_prior_quarter_minimum_zero(db_session, monkeypatch, cutoff,paid,total):
    db=db_session
    seed(db)
    monkeypatch.setattr(cf,'_tax_paid_quarters',lambda db:{'2026-Q3'} if paid else set())
    b=SimpleNamespace(account_name='主力号',as_of_date=date(2026,10,cutoff),closing_balance=500)
    data=cf._quarterly_tax(db,today=date(2026,12,30),balances=[b])
    assert data['counted_total']==total
    assert data['quarters'][0]['applied']==(20 if cutoff==18 and not paid else 0)
    assert cf._quarterly_tax(db,today=date(2026,9,30),balances=[b])['counted_total']==20


def test_month_payment_has_priority_over_earlier_quarter_transfer():
    from app.services.unified_finance_settlement_evidence import tax_cash_evidence
    rows = [dict(id=i,transaction_no=str(i),remark=t,reconciliation_type='tax')
            for i,t in enumerate(('第三季度无票税','7月开票税'),1)]
    events = [dict(id=f'alipay:{i}',amount_cents=-100,date=f'2026-10-0{i}',
                   source_id=f'alipay_flows:{i}') for i in (1,2)]
    costs = [dict(id=f'c{i}',month=f'2026-0{i}',order_id=str(i),category='tax',
                  estimate_cents=100) for i in (7,8)]
    for payments in (events, events[::-1]):
        out = tax_cash_evidence({'alipay_flows':rows}, payments, costs)
        assert sum(e[0]['amount_cents'] for e in out.values())==200
    assert list(tax_cash_evidence({'alipay_flows':rows},events,costs,claimed={'alipay:2'}))==['alipay:1']
    assert not tax_cash_evidence({'alipay_flows':rows},events,costs,verified={'1':False,'2':False})


@pytest.mark.parametrize("linked", [True,False])
def test_only_traceable_historical_provision_in_tax_pool(linked):
    raw = {"observed_at":"2026-12-30T00:00:00+08:00","settings":[], "tables":{
        "orders":[dict(id=9,order_no="H",order_date="2026-08-01",platform="淘宝",status="signed",
                       is_refill=True,qty=1,paid_amount="100",refund_amount="0")] if linked else [],
        "refill_records":[dict(id=9,order_no="H",refill_date="2026-08-01",order_amount="100",
                          commission="2",platform_fee="1",refill_freight="1",alipay_flow_no="ABC")],
        "alipay_flows":[dict(id=8,account="主力号",transaction_no="other",transaction_type="付款",
             transaction_time="2026-10-11",reconciliation_type="tax",amount="-3",remark="第三季度无票税")]}}
    snap=build_snapshot(source=raw)
    out=calculate(snap)["datasets"]
    row=next(r for r in out["cash_treatment"] if r["id"]=="alipay:8")
    assert (row["cleared_cents"],row["pending_cents"])==((200,100) if linked else (0,300))
    tax=next(r for r in out["components"] if r["id"]=="historical-expense:9:tax")
    assert tax["cost_cents"]==200 and not tax["order_id"]
