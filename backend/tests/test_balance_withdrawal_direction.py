from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.finance import AlipayFlow
from app.services.alipay_import import import_alipay_csv
from app.services import unified_finance_bridge as bridge
from app.services.unified_finance_cash_direction import repayment_corrections
from app.services.unified_finance_classification import outflow_audit
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_settlement_evidence import source, flow

NO = '20260506' + '8' * 24
HEADER = '交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注'
LINE = f'2026-05-06 19:08:53,账户存取,"银行,支行",,提现-实时提现,不计收支,200.00,余额,交易成功,{NO},bankref,'


def sample():
    original = {'交易时间': '2026-05-06 19:08:53', '交易分类': '账户存取',
                '商品说明': '提现-实时提现', '收/支': '不计收支', '金额': '200.00', '收/付款方式': '余额',
                '交易状态': '交易成功', '交易订单号': NO, '商家订单号': 'bankref'}
    evidence = {'schema': 'panse.phone-repayment-evidence.v1', 'documents': {'b' * 64: {'verified_original': True}},
                'rows': [dict(flow_id=1, account='主力号', document_sha256='b' * 64, original=original,
                              legacy_match={'id': 1, 'recorded': '2026-05-07T03:08:53'})]}
    row = flow(amount='200.00', transaction_no=NO, transaction_type='账户存取', remark='提现-实时提现',
               reconciliation_type='pending_review', reconciliation_status='open', related_order_no='bankref',
               transaction_time='2026-05-06T19:08:53+00:00')
    return source(alipay_flows=[row]), evidence


def test_balance_debit_is_not_income_expense_or_verified_bank_deposit():
    raw, evidence = sample()
    before = deepcopy(raw)
    snap = build_snapshot(source=raw, cash_direction_evidence=evidence)
    assert before == raw
    result = calculate(snap)
    ds = result['datasets']
    event, = ds['cash_events']
    assert event['amount_cents'] == -20000 and event['date'] == '2026-05-06'
    assert event['kind'] == 'internal_transfer' and not event.get('transfer_id')
    assert build_snapshot(source=snap)['normalized']['cash_events'] == snap['normalized']['cash_events']
    assert not ds['components'] and not snap['normalized']['allocations']
    audit, = outflow_audit(snap['normalized'], result)[0]
    assert audit['needs_review'] and audit['noncost_cents'] == 20000
    assert '银行卡' in audit['treatment'] and '信用卡' not in audit['treatment']
    item, = bridge.inputs(SimpleNamespace(base_row=dict), result, snap)[bridge.LEDGER]
    assert (item['原件依据'], item['原流水分'], item['流水时码']) == ('余额提现', 20000, 20260506190853)


@pytest.mark.parametrize('field,wrong', [('transaction_no','x'),('related_order_no','other'),('amount','199'),
    ('transaction_time','2026-05-07T03:08:54+08:00'),('platform_order_no','order'),('balance','10'),
    ('reconciliation_status','ignored'),('reconciliation_type','parts'),('remark','提现退回'),
    ('transaction_type','收入'),('account','企业号')])
def test_conflicts_preserve_original(field, wrong):
    raw, evidence = sample()
    raw['tables']['alipay_flows'][0][field] = wrong
    assert repayment_corrections(raw['tables'], evidence) == ({}, ['1'])


def test_no_generic_time_window_and_no_repeated_correction():
    raw, evidence = sample()
    evidence['rows'][0].pop('legacy_match')
    assert repayment_corrections(raw['tables'], evidence) == ({}, ['1'])
    row = raw['tables']['alipay_flows'][0]
    row.update(amount='-200.00', transaction_time='2026-05-06T19:08:53+08:00')
    assert repayment_corrections(raw['tables'], evidence)[0]['1']['amount_cents'] == -20000
    raw['tables']['alipay_flows'].append(dict(row, id=2))
    assert repayment_corrections(raw['tables'], evidence) == ({}, ['1'])


@pytest.mark.parametrize('field,wrong', [('交易状态','交易关闭'),('收/支','收入'),('收/付款方式','银行卡'),
                                         ('商品说明','提现退回'),('交易分类','其他')])
def test_only_successful_balance_withdrawal(field, wrong):
    raw, evidence = sample()
    evidence['rows'][0]['original'][field] = wrong
    with pytest.raises(ValueError, match='unsupported_phone_repayment_direction'):
        repayment_corrections(raw['tables'], evidence)


def test_unsigned_import_cannot_create_second_copy(db_session):
    db_session.add(AlipayFlow(account='主力号', transaction_no=NO, transaction_type='账户存取',
                              amount=Decimal('200'), related_order_no='bankref'))
    db_session.commit()
    report = import_alipay_csv(db_session, HEADER+'\n'+LINE, account='主力号')
    assert report.errors and not report.inserted and db_session.query(AlipayFlow).count() == 1


def test_new_import_and_reimport(db_session):
    for expected in (1,0):
        report = import_alipay_csv(db_session, HEADER+'\n'+LINE, account='主力号')
        assert not report.errors and report.inserted == expected
    record = db_session.query(AlipayFlow).one()
    assert record.amount == Decimal('-200') and record.reconciliation_type == 'internal_transfer'
    assert record.counterparty == '银行,支行'


def test_inconsistent_withdrawal_batch_does_not_partially_write(db_session):
    report = import_alipay_csv(db_session, HEADER+'\n'+LINE+'\n'+LINE.replace('bankref','other'), account='主力号')
    assert report.errors and not report.inserted and db_session.query(AlipayFlow).count() == 0

def test_without_authentic_original_no_sign_change():
    raw, evidence = sample()
    evidence['documents']['b' * 64]['verified_original'] = False
    with pytest.raises(ValueError, match='unverified_phone_withdrawal'):
        repayment_corrections(raw['tables'], evidence)


def test_formula_sign_in_feishu_and_closed_transaction_gate():
    class Calc:
        client = SimpleNamespace(state={})
        formulas = {}
        def ref(self, key, label, *a):
            return '['+label+']'
        def formula(self, key, label, expression):
            self.formulas[key,label] = expression
            return self.ref(key,label)
        def filtered(self, *a, **kw):
            return 'sum'
    calc = Calc()
    bridge.install(calc)
    assert calc.formulas[bridge.LEDGER,'有符号分'] == (
        'IF([原件依据]="余额差",[本笔余额分]-[前笔余额分],'
        'IF(OR([原件依据]="还款",[原件依据]="余额提现"),0-ABS([原流水分]),[原流水分]))')
    assert '交易关闭' in calc.formulas[bridge.LEDGER,'实动分']
    assert '待支出' in calc.formulas[bridge.LEDGER,'实动分']


@pytest.mark.parametrize('value,replacement',[('200.00','2.111'),('bankref',''),('200.00','0.00'),
    ('19:08:53','88:88:88'), ('20260506','20260507')])
def test_invalid_new_balance_debit_does_not_write(db_session, value, replacement):
    report = import_alipay_csv(db_session, HEADER+'\n'+LINE.replace(value,replacement), account='主力号')
    assert report.errors and not report.inserted


def test_autoflush_disabled_pending_row_is_not_duplicated(db_session):
    from datetime import datetime
    db_session.add(AlipayFlow(account='主力号', transaction_no=NO, transaction_type='账户存取',
                              transaction_time=datetime(2026,5,6,19,8,53), amount=Decimal('-200'),
                              related_order_no='bankref', reconciliation_type='internal_transfer'))
    with db_session.no_autoflush:
        report = import_alipay_csv(db_session, HEADER+'\n'+LINE, account='主力号', commit=False)
    assert not report.inserted and report.skipped_duplicate == 1
    assert db_session.query(AlipayFlow).count() == 1
