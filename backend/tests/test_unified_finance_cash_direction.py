from copy import deepcopy

import pytest

from tests.test_unified_finance_settlement_evidence import source, flow
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_cash_direction import repayment_corrections


def document():
    return {'schema': 'panse.phone-repayment-evidence.v1', 'documents': {'a' * 64: {'name': 'phone.csv'}},
        'rows': [{'flow_id': 1, 'account': '主力号', 'document_sha256': 'a' * 64,
            'original': {'交易订单号': 'TX1', '交易时间': '2026-07-02 10:00:00', '金额': '150.00',
                '交易分类': '信用借还', '商品说明': '信用卡还款', '收/支': '不计收支',
                '收/付款方式': '账户余额', '交易状态': '还款成功'}}]}


def raw(**changes):
    return source(alipay_flows=[flow(amount='150', reconciliation_type='pending_review', **changes)])


def test_corrects_cash_without_new_expense_or_raw_mutation():
    original = raw()
    before = deepcopy(original)
    snap = build_snapshot(source=original, cash_direction_evidence=document())
    event = snap['normalized']['cash_events'][0]
    assert event['amount_cents'] == -15000 and event['source_category'] == 'credit_repayment'
    assert event['direction_basis']['original_amount_cents'] == 15000
    assert not snap['normalized']['components'] and not snap['normalized']['allocations']
    assert original == before
    result = calculate(snap)
    assert result['datasets']['cash_events'][0]['amount_cents'] == -15000
    assert not result['datasets']['components']
    assert build_snapshot(source=snap)['normalized']['cash_events'] == snap['normalized']['cash_events']
    from app.services.unified_finance_classification import outflow_audit
    rows, checks = outflow_audit(snap['normalized'], result)
    assert rows[0]['noncost_cents'] == 15000 and rows[0]['pending_cents'] == 0
    assert rows[0]['category'] == '信用卡还款' and not rows[0]['needs_review']
    assert '原导入150.00元' in rows[0]['treatment'] and '核为-150.00元' in rows[0]['treatment']


@pytest.mark.parametrize('change', [
    {'amount': '149'}, {'transaction_no': 'OTHER'}, {'account': '企业号'},
    {'transaction_time': '2026-07-02 09:00:00'}, {'balance': '500'},
    {'reconciliation_type': 'factory_payment'}, {'platform_order_no': 'O1'}])
def test_changed_identity_or_classification_is_not_overridden(change):
    original = raw()
    original['tables']['alipay_flows'][0].update(change)
    corrections, gaps = repayment_corrections(original['tables'], document())
    assert not corrections and gaps == ['1']


def test_existing_negative_and_timezone_are_idempotent():
    original = raw()
    original['tables']['alipay_flows'][0].update(amount='-150', transaction_time='2026-07-02T02:00:00+00:00')
    snap = build_snapshot(source=original, cash_direction_evidence=document())
    assert snap['normalized']['cash_events'][0]['amount_cents'] == -15000
    assert not snap['normalized']['components']


def test_duplicate_transaction_cannot_be_corrected_twice():
    original = raw()
    original['tables']['alipay_flows'].append({**original['tables']['alipay_flows'][0], 'id': 2})
    assert repayment_corrections(original['tables'], document()) == ({}, ['1'])


@pytest.mark.parametrize('key,value', [('收/付款方式','银行卡'), ('交易状态','还款失败'), ('商品说明','其他转账')])
def test_other_neutral_transactions_do_not_inherit_this_direction(key, value):
    evidence = document()
    evidence['rows'][0]['original'][key] = value
    with pytest.raises(ValueError, match='unsupported_phone_repayment_direction'):
        repayment_corrections(raw()['tables'], evidence)
