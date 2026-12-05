import copy
import hashlib

import pytest

from app.services import unified_finance_period_control as pc


def content():
    return ('起止时间:2026-07-01 00:00:00至2026-07-31 23:59:59\n'
        '交易号,交易创建时间,类型,金额（元）,收/支,交易状态,成功退款（元）,资金状态\n'
        'A,2026-07-02 10:00:00,转账,100,收入,交易成功,0,已收入\n'
        'B,2026-07-03 10:00:00,购物,50,支出,交易成功,10,已支出\n'
        'C,2026-07-04 10:00:00,退款,10,不计收支,退款成功,0,已收入\n'
        'D,2026-07-05 10:00:00,还款,30,不计收支,还款成功,0,资金转移\n'
        '共4笔记录\n已收入:1笔,100.00元\n已支出:1笔,40.00元\n').encode()


def parse(body=None):
    body = body or content()
    return pc.auto_statement_evidence(body, filename='交易记录.csv',
        expected_sha256=hashlib.sha256(body).hexdigest(), account='主力号')


def test_original_refund_column_reduces_statistics_once_neutral_amounts_remain():
    d = parse()
    assert d['ok'], d['issues']
    assert d['basis'] == 'transaction_statistics' and not d['cash_statement_verified']
    assert d['measured'] == {'row_count': 4, 'income_cents': 10000, 'expense_cents': 4000}
    assert [r['original_amount_cents'] for r in d['rows']] == [10000, 5000, 1000, 3000]
    assert all('amount_cents' not in r for r in d['rows'])
    assert 'opening_cents' not in d['controls'] and 'closing_cents' not in d['controls']


@pytest.mark.parametrize('old,new,issue', [
    ('40.00元', '30.00元', 'original_control_mismatch:expense_cents'),
    ('共4笔', '共3笔', 'original_control_mismatch:row_count'),
    ('交易成功,10,已支出', '交易成功,51,已支出', 'invalid_original_row:'),
    ('交易成功,10,已支出', '交易成功,,已支出', 'invalid_original_row:'),
    ('交易成功,10,已支出', '交易成功,10,待支出', 'invalid_original_row:'),
    ('30,不计收支', '30,未知', 'invalid_original_row:'),
])
def test_bad_original_cells_and_pending_funds_are_not_silently_counted(old, new, issue):
    d = parse(content().replace(old.encode(), new.encode()))
    assert not d['ok'] and any(x.startswith(issue) for x in d['issues'])


def test_unpaid_family_payment_request_counts_as_record_but_not_paid_expense():
    body = content().replace('共4笔记录'.encode(),
        ('E,2026-07-06 10:00:00,即时到账交易,380,支出,已申请代付,0,待支出\n共5笔记录').encode())
    d = parse(body)
    assert d['ok'], d['issues']
    assert d['measured'] == {'row_count': 5, 'income_cents': 10000, 'expense_cents': 4000}
    pending = d['rows'][-1]
    assert pending['original_amount_cents'] == pending['pending_expense_cents'] == 38000
    assert pending['statistics_income_cents'] == pending['statistics_expense_cents'] == 0
    assert 'amount_cents' not in pending and not d['cash_statement_verified']
    inconsistent = body.replace('已申请代付,0,待支出'.encode(), '已申请代付,1,待支出'.encode())
    assert not parse(inconsistent)['ok']


def test_transaction_statistics_never_claim_cash_reconciliation_or_conflict_with_cash_document():
    stats = parse()
    result = pc.reconcile_account_month(account='主力号', month='2026-07', documents=[stats], cash_rows=[])
    assert not result['ok'] and not result['movements_verified']
    assert result['transaction_statistics'][0]['ok']
    assert result['source_controls'] == {} and result['missing_rows'] is None
    assert 'transaction_statistics_not_cash_statement' in result['issues']
    from tests.test_unified_finance_period_control import document, cash_rows
    cash_doc = document()
    # Different month statistics cannot affect January's real cash controls.
    assert pc.reconcile_account_month(account='主力号', month='2026-01',
        documents=[stats, cash_doc], cash_rows=cash_rows())['ok']
    from tests.test_unified_finance_period_control import raw_statement
    july_cash=document(raw_statement().replace(b'2026-01',b'2026-07'))
    july_rows=cash_rows()
    for row in july_rows:row['transaction_time']=row['transaction_time'].replace('2026-01','2026-07')
    result=pc.reconcile_account_month(account='主力号',month='2026-07',
        documents=[stats,july_cash],cash_rows=july_rows)
    assert result['ok'] and result['movements_verified']
    assert len(result['transaction_statistics'])==1
    changed = copy.deepcopy(stats); changed['measured']['expense_cents'] = 1
    result = pc.reconcile_account_month(account='主力号', month='2026-07', documents=[changed], cash_rows=[])
    assert 'statement_evidence_changed' in result['issues']


def test_identical_transaction_rows_are_not_accepted_even_when_totals_are_adjusted():
    row='D,2026-07-05 10:00:00,还款,30,不计收支,还款成功,0,资金转移\n'.encode()
    d=parse(content().replace(row,row+row).replace('共4笔'.encode(),'共5笔'.encode()))
    assert not d['ok'] and 'duplicate_rows_inside_original' in d['issues']


def test_revalidated_phone_direction_is_used_in_private_cash_comparison_only():
    from tests.test_unified_finance_cash_direction import raw, document
    from app.services.unified_finance_source import build_snapshot
    snap = build_snapshot(source=raw(), cash_direction_evidence=document())
    before = copy.deepcopy(snap)
    result = pc.capture_archive_controls(snap, as_of='2026-07-31', months=['2026-07'])
    c = next(r for r in result['controls'] if r['account'] == '主力号')
    assert c['erp_controls']['expense_cents'] == 15000
    assert c['direction_recoveries'][0]['direction_basis']['original_amount_cents'] == 15000
    assert not any('raw_normalized' in x for x in c['issues'])
    assert not c['ok']  # phone proof is not a full monthly balance statement
    assert snap == before
    snap['normalized']['cash_events'][0]['direction_basis']['document_sha256'] = 'b'*64
    result = pc.capture_archive_controls(snap, as_of='2026-07-31', months=['2026-07'])
    c = next(r for r in result['controls'] if r['account'] == '主力号')
    assert 'raw_normalized_cash_identity_or_amount_conflict' in c['issues']
    assert not c['direction_recoveries']


def test_statistics_have_a_separate_readable_table_without_cash_posting():
    from app.services.unified_finance_directory import foundation_rows
    from app.services.unified_finance_catalog import get_catalog
    snapshot={'account_control_evidence':{'documents':[parse()]}, 'source_counts':{},
        'normalized':{}, 'source_datasets':{}}
    rows=foundation_rows(snapshot, {'datasets':{}}, 8)
    assert len(rows['control_08']) == 1
    row=rows['control_08'][0]
    assert '交易统计已对上' in row['处理结果']
    assert '支出 40/40' in row['处理结果']
    assert '金额' not in row  # a control result is not a new transaction
    assert any(r['table_key']=='control_08' and r['read_only'] for r in get_catalog()['support_tables'])
