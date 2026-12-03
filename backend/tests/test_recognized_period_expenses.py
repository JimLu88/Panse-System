from datetime import date
from decimal import Decimal as D
import pytest
from app.models.marketing import DailyOperation
from app.services import recognized_expense_service as expenses
from app.services import order_financials as fin
from app.api.reports import _business_month, per_order_reconcile


def add(db, amount, day=date(2026,9,4), kind=expenses.RECOGNIZED, tx='software'):
    db.add(DailyOperation(record_date=day,category='AI与软件',item='AI费用',
        expense_type=kind,amount=D(amount),payment_account='主力号',alipay_flow_no=tx))
    db.flush()


def test_recognized_cost_reaches_monthly_profit_and_details(db_session):
    before=_business_month(db_session,2026,9)
    add(db_session,'1330')
    after=_business_month(db_session,2026,9)
    assert after['total_expense'] == before['total_expense']+1330
    assert after['net_profit'] == before['net_profit']-1330
    assert after['real_revenue']==before['real_revenue']
    assert after['operating_expense_items'][0]['transaction_no']=='software'
    assert _business_month(db_session,2026,10)['operating_expense']==0


def test_raw_rent_install_tax_never_added_twice(db_session):
    for i,category in enumerate(('房租','税费','物流/安装','人员费用')):
        add(db_session,'500',kind=category,tx=str(i))
    assert expenses.summary(db_session,date(2026,9,1),date(2026,9,30))['total']==0


def test_later_refund_is_signed_and_does_not_rewrite_old_month(db_session):
    add(db_session,'1330')
    add(db_session,'-30',date(2026,10,1),tx='refund-software')
    assert expenses.summary(db_session,date(2026,9,1),date(2026,9,30))['total']==D('1330')
    assert expenses.summary(db_session,date(2026,10,1),date(2026,10,31))['total']==D('-30')
    assert expenses.summary(db_session,date(2026,9,1),date(2026,10,31))['total']==D('1300')


def test_duplicate_recognition_is_not_silently_double_counted(db_session):
    add(db_session,'100')
    add(db_session,'100')
    with pytest.raises(ValueError,match='重复流水'):
        expenses.summary(db_session,date(2026,1,1),date(2026,12,31))


def test_annual_fixed_and_expenses_equal_sum_of_months(db_session):
    add(db_session,'1330');add(db_session,'1150',date(2026,10,3),tx='oct')
    whole=fin.accounting_summary(db_session,date(2026,1,1),date(2026,12,31))
    months=[_business_month(db_session,2026,m) for m in range(1,13)]
    assert whole['fixed']==D('3333.33')*12
    assert whole['operating_expenses']==D('2480')
    assert float(whole['net'])==pytest.approx(sum(x['net_profit'] for x in months),abs=.01)


def test_per_order_month_total_includes_same_period_expense(db_session):
    add(db_session,'1330')
    table=_business_month(db_session,2026,9)
    detail=per_order_reconcile(year=2026,month=9,db=db_session)
    assert detail['subtotal']['operating_expense']==1330
    assert detail['subtotal']['period_net_profit']==table['net_profit']


def test_export_formula_includes_fifth_expense_without_overwriting(db_session):
    from app.models.order import Order
    from app.api.reports import _build_reconcile_workbook_all
    db_session.add(Order(order_no='1234567890123456789',platform='淘宝',qty=1,
        order_date=date(2026,9,1),status='paid',paid_amount=D('1000'),actual_cost=D('500')))
    add(db_session,'1330')
    wb=_build_reconcile_workbook_all(db_session,[(2026,9)])
    ws=wb.worksheets[0]
    row=next(i for i in range(1,ws.max_row+1) if ws.cell(i,1).value=='日常费用')
    assert ws.cell(row,2).value==1330
    assert ws.cell(row+1,1).value=='本月真实净利'
    assert f'SUM(B{row-4}:B{row})' in ws.cell(row+1,2).value
