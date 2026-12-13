"""Ten checks on shadow-only reconciliation; no external effects."""
from datetime import datetime
from copy import deepcopy

import pytest
from app.cli import unified_finance_backup as backup
from app.services import unified_finance_monthly_bills as bills
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_parameters import month_ranges, bill_rules
from app.services.unified_finance_period_control import digest, reconcile_account_month

OID = "1234567890123456789"


def run_case(*, owner=OID, refund=10, cash=10, mirror=False):
    detail = dict(order_no=owner, sub_order_no='100002')
    order = dict(order_no=OID, id=1, order_date="2026-04-02", status="completed",
                 qty=1, sku_code='S', paid_amount='100', refund_amount=str(refund))
    day = '2026-05-12T09:10:00+08:00'
    def statement(key, income, expense, entry, note=''):
        return dict(id=key, order_no=OID, pay_no=str(key), income=str(income),
                    expense=str(expense), entry_type=entry, remark=note, settle_time=day)
    docs = [statement(1,100,0,'交易付款'),statement(2,0,5,'交易分账','消费券扣款')]
    if mirror:
        docs.append(statement(3,0,cash,'交易退款'))
    ev = dict(id=1,account="企业号",transaction_no='3',transaction_type='交易退款',
              reconciliation_type='refund',transaction_time=day,amount=str(-cash),
              related_order_no="100002_999",remark="售后退款-T200P"+OID)
    src = dict(observed_at=day, settings=[], tables=dict(orders=[order],order_details=[detail],
               order_settlements=docs,alipay_flows=[ev]))
    snapshot=build_snapshot(source=src, as_of='2026-05-30', year=2026)
    before=deepcopy(snapshot)
    result=calculate(snapshot)['datasets']
    assert before==snapshot
    return result


def test_01_dated_cross_month_child():
    data=run_case()
    assert data["refunds"][0]['event_date']=='2026-05-12'
    assert data['refunds'][0]['month']=='2026-04'
    assert data['receivables'][0]['received_cents']==8500


@pytest.mark.parametrize('args',[dict(owner="elsewhere"),dict(cash=8)])
def test_02_conflict_not_joined(args):
    data=run_case(**args)
    assert not data['refunds'][0].get('event_date')
    assert 'alipay_flows:1' not in data['receivables'][0]['evidence']['source_ids']


def test_03_no_duplicate_statement():
    data=run_case(mirror=True)
    assert data['receivables'][0]['received_cents']==8500


def test_04_coupon_not_customer_debt_or_expense():
    data=run_case()
    r=data['receivables'][0]
    assert (r['coupon_clearing_cents'],r['receivable_cents'],r['refund_due_cents'])==(500,0,0)
    assert data['coupon_clearing'][0]['merchant_cents']==0


def test_05_survivor():
    parent=dict(order_no='A',paid_amount=100,refund_amount=60,sku_code='X')
    children=[dict(source='import',sub_order_no='a',sku_code='X',qty=1,amount=60,
                   line_status='cancelled',refund_status='退款成功',refund_amount=60),
              dict(source='import',sub_order_no='b',sku_code='Y',line_status='signed',qty=1,amount=40)]
    assert bills.retained_sku(parent,children)['sku_code']=='Y'
    assert parent['sku_code']=='X'
    assert bills.retained_sku(dict(parent, paid_amount=90,refund_amount=50),children)['uncertain_sku']
    assert bills.retained_sku(dict(parent, paid_amount=40,refund_amount=0),children)['sku_code']=='Y'
    assert bills.retained_sku(parent,children+children[1:])['uncertain_sku']


def test_06_bills():
    n={}
    assert bills._label(n,'3-5月玻璃','2026-06-01','a')==('2026-03','2026-05','glass')
    assert bills._label(n,'3–5月玻璃','2026-06-01','a')==('2026-03','2026-05','glass')
    assert not bills._label(n,'3-5月玻璃和五金','2026-06-01','a')
    assert n['gaps'][0]['blocking']
    assert not bills._label(n,'3-5月玻璃 未付','2026-06-01','a')
    rules=bill_rules(None)
    rules['月结·玻璃']=['新分项']
    assert not bills._label({'master_controls':{'bill_rules':rules}},'3-5月玻璃','2026-06-01','b')


@pytest.mark.parametrize('cents',[30000,30001,29999])
def test_07_no_cross_year_double(cents):
    shares=[]
    for year,month in ((2026,'2026-12'),(2027,'2027-01')):
        s=dict(year=year,as_of=str(year)+'-12-31',tables=dict(orders=[dict(order_no='O',sku_code='S',qty=1)],
           pricing_sku_costs=[dict(sku_code='S',glass='10')],
           alipay_flows=[dict(id=1,amount=str(-cents/100),remark='2026年12-2月玻璃',transaction_time='2026-12-03')]),
           normalized=dict(orders=[dict(id='O',month=month)],payments=[],budgets=[],allocations=[],gaps=[],
           components=[dict(id='order:O:parts',order_id='O',estimate_cents=10000,quantity=1,actuals=[],month=month)],
           cash_events=[dict(id='alipay:1',amount_cents=-cents,date='2026-12-03')]))
        shares.append(bills.apply_monthly_supplier_bills(s)[0]['allocated_cents'])
    assert sum(shares)==cents
    assert shares[0]==(cents+1)//3


def test_08_fragment_overlap_is_not_balance():
    day='2026-03-02T12:00:00+08:00'
    totals=dict(row_count=1,income_cents=100,expense_cents=0)
    doc=dict(account='企业号',sha256='a'*64,issues=['missing_or_invalid_control:closing_cents'],
        measured=totals,controls=dict(**totals,coverage_start=day,coverage_end=day),
        rows=[dict(transaction_no='T',timestamp=day,amount_cents=100,balance_cents=200,kind='收款')])
    doc['evidence_hash']=digest(doc)
    cash=[dict(id=1,account='企业号',transaction_no='T',transaction_type='收款',transaction_time=day,amount='1',balance='2')]
    r=reconcile_account_month(account='企业号',month='2026-03',documents=[doc,doc],cash_rows=cash)
    assert r['fragment_check']['matched_rows']==1 and not r['ok']


def test_09_no_range_gap():
    rows=[dict(month=m) for m in ('2025-12','2026-01','2026-02','2026-04')]
    assert len(list(month_ranges(rows)))==5
    with pytest.raises(ValueError):
        list(month_ranges(rows+rows))


def test_10_writer_busy_does_not_consume_real_retries(tmp_path):
    def busy(*args,**kwargs):raise BlockingIOError()
    def done(*args,**kwargs):return dict(backup_id="verified",path="ok")
    def tick(minute,fn):
        return backup.daily_tick(tmp_path/'in',tmp_path/'out',now=datetime(2026,12,13,6,minute,tzinfo=backup.ZONE),backup_fn=fn)
    for minute in range(4):
        assert tick(minute,busy)['attempts']==0
    assert tick(4,done)['state']=='completed'
