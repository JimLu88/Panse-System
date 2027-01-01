from datetime import date
from decimal import Decimal as D
from app.models.finance import AlipayFlow
from app.services import mixed_account_classification as mixed

def flow(db, no, amount, remark='', counterparty='某商户', account='主力号'):
    f = AlipayFlow(account=account, transaction_no=no, amount=D(str(amount)),
                   remark=remark, counterparty=counterparty, reconciliation_status='open')
    db.add(f)
    db.flush()
    return f

def test_mixed_account_purpose_precedes_person_and_refund_product(db_session):
    assert mixed.classify(db_session, flow(db_session,'salary',-5000,'工资','李爱群')) == 'salary'
    assert mixed.classify(db_session, flow(db_session,'ai',-30,'退款易软件购买')) == 'ai_software'
    assert mixed.classify(db_session, flow(db_session,'rent',-3500,'房租')) == 'rent'
    assert mixed.classify(db_session, flow(db_session,'sample',-500,'打样开发费')) == 'sample_development'
    assert mixed.classify(db_session, flow(db_session,'unknown',-500,'亲情卡代付','魏佳音')) == 'pending_review'

def test_internal_transfer_requires_unique_other_side(db_session):
    f = flow(db_session,'transfer',5000,'转账','义乌市畔色')
    assert mixed.classify(db_session, f) == 'pending_review'
    flow(db_session,'transfer',-5000,'转账',account='企业号')
    assert mixed.classify(db_session, f) == 'internal_transfer'

def test_reclassify_is_audited_idempotent_and_preserves_human(db_session):
    from app.services import field_change_service
    f = flow(db_session,'old',-50,'AI费用')
    f.reconciliation_type='boguan_payment'
    assert len(mixed.reclassify(db_session)['changes']) == 1
    assert f.reconciliation_type == 'boguan_payment'
    mixed.reclassify(db_session,apply=True)
    assert f.reconciliation_type == 'ai_software'
    assert not mixed.reclassify(db_session,apply=True)['changes']
    g = flow(db_session,'human',-20,'AI费用')
    g.reconciliation_type='boguan_payment'
    field_change_service.record(db_session,table='alipay_flows',pk=g.id,field='reconciliation_type',
                                old=None,new='boguan_payment',source='web')
    mixed.reclassify(db_session,apply=True)
    assert g.reconciliation_type == 'boguan_payment'

def test_no_two_debits_can_consume_same_transfer_credit(db_session):
    a = flow(db_session, 'two', -100, account='企业号')
    flow(db_session, 'two', -100, account='企业号')
    b = flow(db_session, 'two', 100)
    assert not mixed.paired_transfer(db_session, a)
    assert not mixed.paired_transfer(db_session, b)


def test_transfer_pair_is_unique_across_all_accounts(db_session):
    a = flow(db_session, 'three-accounts', -100, account='企业号')
    flow(db_session, 'three-accounts', -100, account='佳宝号')
    b = flow(db_session, 'three-accounts', 100)
    assert not mixed.paired_transfer(db_session, a)
    assert not mixed.paired_transfer(db_session, b)

def test_software_name_never_creates_customer_refund(db_session):
    from app.models.order import Order
    from app.services.alipay_flow_router_service import create_aftersales_from_flows
    db_session.add(Order(order_no='1234567890123456789', platform='淘宝', qty=1))
    f = flow(db_session, 'software', -30, '退款易软件高级版购买')
    f.platform_order_no = '1234567890123456789'
    f.reconciliation_type = 'refund'
    db_session.flush()
    assert create_aftersales_from_flows(db_session) == 0

def test_review_idempotence_and_human_resolution_preserved(db_session):
    from app.services.finance_review_service import flow_review, register_pending
    from app.models.exception import DataException
    f = flow(db_session, 'proxy', -500, '亲情卡代付')
    f.reconciliation_type = 'pending_review'
    row, created = flow_review(db_session, f, reason='缺原购物订单', evidence=['bill:1'])
    assert created and register_pending(db_session) == 0
    assert row.context['evidence'] == ['bill:1']
    row.status = 'resolved'
    row.resolved_by = '财务'
    db_session.flush()
    same, created = flow_review(db_session, f, reason='重复扫描')
    assert same.id == row.id and not created and same.status == 'resolved'
    assert db_session.query(DataException).count() == 1

def test_router_cannot_assign_same_payment_twice_or_choose_nearest(db_session):
    from app.models.marketing import DailyOperation, OutsourcingExpense
    from app.services.alipay_flow_router_service import match_daily_operations, match_outsourcing
    from datetime import datetime
    for no, day in [('one', 1), ('two', 2)]:
        f = flow(db_session, no, -100, '办公用品')
        f.transaction_time = datetime(2026, 9, day)
    r = DailyOperation(record_date=date(2026, 9, 1), amount=D('100'))
    db_session.add(r)
    db_session.flush()
    assert match_daily_operations(db_session) == 0  # nearer is not proof
    db_session.add(OutsourcingExpense(payee='已付款', amount=D('100'), alipay_flow_no='two'))
    db_session.flush()
    assert match_daily_operations(db_session) == 1
    salary = OutsourcingExpense(payee='另一笔', amount=D('100'), payment_date=date(2026, 9, 1))
    db_session.add(salary)
    db_session.flush()
    assert match_outsourcing(db_session) == 0
    assert salary.alipay_flow_no is None


def test_internal_principal_and_unreviewed_flow_never_match_expense(db_session):
    from datetime import datetime
    from app.models.marketing import DailyOperation
    from app.services.alipay_flow_router_service import match_daily_operations
    from app.services.expense_flow_match_service import match_expense_flows
    for i, category in enumerate(['internal_transfer', 'deposit', 'pending_review']):
        f = flow(db_session, 'principal' + str(i), -(100 + i))
        f.transaction_time = datetime(2026, 9, 1)
        f.reconciliation_type = category
        db_session.add(DailyOperation(record_date=date(2026, 9, 1), amount=D(100 + i)))
    db_session.flush()
    assert match_daily_operations(db_session) == 0
    assert match_expense_flows(db_session).matched['日常经营'] == 0


def test_reclassify_preserves_existing_ledger_owner(db_session):
    from app.models.marketing import DailyOperation
    f = flow(db_session, 'owned', -30, '退款易软件')
    f.reconciliation_type = 'boguan_payment'
    db_session.add(DailyOperation(amount=D('30'), alipay_flow_no='owned'))
    db_session.flush()
    result = mixed.reclassify(db_session, apply=True)
    assert f.id in result['protected_ids']
    assert f.reconciliation_type == 'boguan_payment'


def _two_exports(db):
    from datetime import datetime
    from app.services import account_registry_service
    account_registry_service.invalidate()
    a = flow(db, 'mirror', '-613.36', '货款')
    a.transaction_type = '手机账单支出'
    a.reconciliation_type = 'boguan_payment'
    b = flow(db, 'mirror', '613.36', account='佳宝号')
    b.transaction_type = '转账'
    b.balance = D('1300')
    b.transaction_time = datetime(2025, 1, 7, 8)
    c = flow(db, 'mirror', '613.36', account='佳宝号')
    c.transaction_type = '转账红包'
    a.transaction_time = c.transaction_time = datetime(2025, 1, 7, 13, 42, 21)
    db.flush()
    return a, b, c


def test_mobile_debit_excludes_duplicate_wallet_credit(db_session):
    a, b, c = _two_exports(db_session)
    assert mixed.classify(db_session, a) == 'internal_transfer'
    assert mixed.reclassify(db_session, apply=True)['changes'][0]['id'] == a.id
    assert a.reconciliation_type == 'internal_transfer'
    assert b.reconciliation_type is c.reconciliation_type is None
    assert not mixed.reclassify(db_session)['changes']


def test_mobile_debit_rejects_ambiguous_or_owned_receipt(db_session):
    from datetime import timedelta
    a, b, c = _two_exports(db_session)
    for row, attr, value in [
        (a, 'platform_order_no', 'other'), (a, 'reconciliation_type', 'refund'),
        (a, 'transaction_time', c.transaction_time + timedelta(seconds=1)),
        (c, 'amount', D('613.37')), (c, 'account', '其他账户'),
        (b, 'balance', None), (b, 'transaction_time', b.transaction_time + timedelta(days=1)),
        (c, 'reconciliation_type', 'customer_payment'), (c, 'related_order_no', 'other'),
        (b, 'reconciliation_status', 'matched')
    ]:
        previous = getattr(row, attr)
        setattr(row, attr, value)
        db_session.flush()
        assert not mixed.paired_transfer(db_session, a), attr
        setattr(row, attr, previous)
    db_session.flush()
    assert mixed.paired_transfer(db_session, a)
    flow(db_session, 'mirror', '-1.01', account='企业号')
    assert not mixed.paired_transfer(db_session, a)

def test_itemized_material_and_freight_go_to_one_purchase(db_session):
    from app.services.alipay_flow_router_service import create_purchases_from_unclassified
    from app.models.order import PartPurchase
    from sqlalchemy import select
    db = db_session
    for n, memo in enumerate(("大板5块-含运费", "9mm 12张贴皮1440 买木皮+运费", "大板 5 块-不含运费")):
        f = flow(db, f"mixed-{n}", -1340, memo)
        assert mixed.classify(db, f) is None
    assert create_purchases_from_unclassified(db) == 3
    assert create_purchases_from_unclassified(db) == 0
    rows = db.scalars(select(PartPurchase)).all()
    assert len(rows)==3 and all(p.total_amount==D("1340") and not p.material_code for p in rows)


def test_itemized_boards_do_not_override_freight_only_or_refunds(db_session):
    from app.services.accessory_capture_service import board_purchase_with_freight, service_payment
    for n, memo in enumerate(("大板5块运费", "多层板3张另付运费", "木皮5张只付运费", "木皮12张补运费",
                              "贴皮12张+运费退款", "顶柜玻璃补发安装", "大板含运费")):
        assert not board_purchase_with_freight(memo)
        assert service_payment(memo)
    assert mixed.classify(db_session, flow(db_session,"freight", -50,"大板5块运费"))=="logistics"
    assert mixed.classify(db_session, flow(db_session,"refund", -50,"贴皮12张+运费退款"))=="refund"
    assert mixed.classify(db_session, flow(db_session,"courier",-50,"大板5块含运费","德邦"))=="logistics"
