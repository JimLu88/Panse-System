from datetime import date, datetime
from decimal import Decimal as D

import pytest
from app.api.reports import _business_month, per_order_reconcile
from app.models.finance import AlipayFlow
from app.models.order import Order
from app.services import order_financials as finance
from app.services.unified_finance_platform_extras import SERVICE_LABEL
from app.services.unified_finance_formulas import MAIN_KNOWN_FLAGS

OID='3316624898049022790'


def charge(key='A', amount='-1.17'):
    return AlipayFlow(transaction_no=key, transaction_time=datetime(2026, 7, 1),
        remark=SERVICE_LABEL+'_订单号'+OID, amount=D(amount), account='企业号',
        transaction_type='其他', reconciliation_type='platform_fee')


def sale(**kw):
    return Order(**dict(dict(order_no=OID, platform='淘宝', order_date=date(2026, 6, 10),
        status='signed', paid_amount=D('100'), refund_amount=D('0'), actual_cost=D('20')), **kw))


def net(db,month):
    month_net=_business_month(db,2026,month)['net_profit']
    assert month_net==per_order_reconcile(2026,month,db)['subtotal']['period_net_profit']
    return D(str(month_net))


@pytest.mark.parametrize('changes,delta',[
    ({},'1.17'),({'is_refill':True},'1.17'),({'status':'cancelled'},'1.17'),
    ({'refund_amount':D('100')},'1.17'),
    ({'platform_fee':D('0'),'platform_field_state':{'platform_fee_basis':'confirmed_amount'}},'1.17'),
    ({'platform_fee':D('1.77'),'platform_field_state':{'platform_fee_basis':'confirmed_amount'}},'0'),
])
def test_single_debit_in_both_reports(db_session,changes,delta):
    db=db_session
    db.add(sale(**changes));db.flush()
    june,july=net(db,6),net(db,7)
    db.add(charge());db.flush()
    assert june-net(db,6)==D(delta)
    assert july==net(db,7)


def test_missing_order_moves_to_original_month_once(db_session):
    db=db_session
    before=net(db,7)
    db.add(charge());db.flush()
    assert before-net(db,7)==D('1.17')
    db.add(sale());db.flush()
    assert net(db,7)==before
    assert finance.load_coefficients(db)['service_fees']['orders'][OID][0]==D('1.17')


def test_ambiguous_duplicate_and_unpaired_credit(db_session):
    db=db_session
    db.add_all([sale(),charge(),charge('B','1.17')]);db.flush()
    assert finance.load_coefficients(db)['service_fees']['orders'][OID][0]==D('1.17')
    db.add(charge());db.flush()
    assert not finance.load_coefficients(db)['service_fees']['orders']


def test_explicit_receipt_basis_vs_rate(db_session):
    o=sale(shop_received_amount=D('98.23'))
    coef=finance.load_coefficients(db_session)
    coef['service_fees']['orders'][OID]=(D('1.17'),D('0.60'))
    assert finance.platform_deduction(o,coef)==D('1.77')
    o.shop_received_amount=None
    assert finance.platform_deduction(o,coef)==finance._base_platform_deduction(o,coef)+D('1.17')


def test_fixed_expense_is_independent_of_unpriced_order():
    from tests.test_unified_finance_formula_topology import full, SPECIAL
    client, calc=full({k:[k] for k in SPECIAL})
    for table in ('calculation_03','calculation_04'):
        names=calc._formula_names[table]
        assert '固定费用分' not in MAIN_KNOWN_FLAGS[table]
        display=client.fields(table)[names['固定费用合计']]['property']['formula_expression']
        assert 'COUNTA' in display and 'rent' in display and '待核金额' in display
        assert client.fields(table)[names['固定费用分']]['field_id'] in display
        assert client.fields(table)[names['成本已知']]['field_id'] not in display


def test_shadow_duplicated_debit_is_held_for_review():
    from tests.test_unified_finance_platform_extras import source, extras, build_snapshot
    raw=source()
    flows=raw['tables']['alipay_flows']
    flows.append(dict(flows[0],id=2))
    snap=build_snapshot(source=raw)
    assert not extras(snap)
    assert any(g['code']=='platform_extra_coverage_review' for g in snap['normalized']['gaps'])
