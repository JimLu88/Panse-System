"""Observed original export shapes; no business or legacy ledger changes."""
import hashlib

import pytest

from app.services.unified_finance_period_control import auto_statement_evidence


def enterprise(summary=None):
    return ('#支付宝账务明细查询\n'
        '#起始日期：[2026年10月15日 00:00:00]   终止日期：[2026年10月16日 00:00:00]\n'
        '账务流水号,业务流水号,发生时间,收入金额（+元）,支出金额（-元）,账户余额（元）,业务类型\n'
        '1,10001,2026-10-15 09:00:00,10.00,,110.00,交易付款\n'
        '2,10001,2026-10-15 09:01:00,,-3.00,107.00,分账\n'
        '#账务明细列表结束\n'+(summary if summary is not None else
        '#支出合计：1笔，共-3.00元\n#收入合计：1笔，共10.00元\n')).encode()


def parse(body):
    return auto_statement_evidence(body,filename='original.csv',
        expected_sha256=hashlib.sha256(body).hexdigest(),account='企业号')


@pytest.mark.parametrize("case", ["exact", "marker", "wrong_sum", "boundary", "late", "partial", "cutoff", "missing"])
def test_enterprise_month_ending_at_exclusive_midnight(case):
    from app.services.unified_finance_period_control import reconcile_account_month
    body = enterprise().decode().replace("10月15日", "10月01日").replace("10月16日", "11月01日")
    if case == "marker":
        body = body.replace("1,10001,", "1234567890123456,,2026-10-01 00:00:01,0,0,0,账户开户\n1,10001,")
        body = body.replace("收入合计：1笔", "收入合计：2笔")
    if case == "wrong_sum":
        body = body.replace("共10.00元", "共12.00元")
    if case == "boundary":
        body = body.replace("2026-10-15 09:01:00", "2026-11-01 00:00:00")
    if case == "late":
        body = body.replace("11月01日", "11月02日")
    if case == "partial":
        body = body.replace("10月01日", "10月02日")
    doc = parse(body.encode())
    rows = [dict(id=i, transaction_no="10001", account="企业号", transaction_type=kind,
                 amount=amount, balance=balance, transaction_time=f"2026-10-15 09:0{i}:00")
            for i, (kind, amount, balance) in enumerate([("交易付款", "10", "110"), ("分账", "-3", "107")])]
    if case == "missing":
        rows.pop()
    result = reconcile_account_month(account="企业号", month="2026-10", documents=[doc],
        cash_rows=rows, as_of="2026-10-30" if case == "cutoff" else "2026-10-31")
    assert not result["ok"]
    assert result["movements_verified"] == (case in ("exact", "marker"))
    if case in ("boundary", "partial", "cutoff", "late"):
        assert not result["documents"]
    else:
        assert result["documents"] == [doc["sha256"]]
        assert "missing_or_invalid_control:closing_cents" in result["issues"]
        assert result["source_controls"]["coverage_end"] == "2026-11-01T00:00:00+08:00"
        assert result["missing_rows"] == int(case == "missing")


def test_observed_enterprise_dates_signed_totals_and_literal_counts():
    d=parse(enterprise())
    assert d['controls']==dict(coverage_start='2026-10-15T00:00:00+08:00',
        coverage_end='2026-10-16T00:00:00+08:00',row_count=2,income_cents=1000,expense_cents=300)
    assert d['measured']==dict(row_count=2,income_cents=1000,expense_cents=300)
    assert d['issues']==['missing_or_invalid_control:closing_cents','missing_or_invalid_control:opening_cents']
    assert not d['ok']  # Neither missing balance is invented from transactions.
    assert len(d['layout']['controls']['row_count']['cells'])==2


@pytest.mark.parametrize('before,after,issue',[
    ('共-3.00元','共-4.00元','original_control_mismatch:expense_cents'),
    ('共10.00元','共11.00元','original_control_mismatch:income_cents'),
    ('收入合计：1笔','收入合计：2笔','original_control_mismatch:row_count'),
    ('2026年10月15日','2026年10月17日','original_coverage_conflict'),
])
def test_true_original_disagreements_remain_visible(before,after,issue):
    d=parse(enterprise().replace(before.encode(),after.encode()))
    assert issue in d['issues']
    assert not d['ok']


def test_missing_or_duplicate_totals_never_filled_from_rows():
    for summary in ('#支出合计：1笔，共-3.00元\n',
                    '#支出合计：1笔，共-3.00元\n#收入合计：1笔，共10.00元\n#收入合计：1笔，共10.00元\n'):
        d=parse(enterprise(summary))
        assert 'income_cents' not in d['controls']
        assert 'row_count' not in d['controls']
        assert 'missing_or_invalid_control:income_cents' in d['issues']
        assert d['measured']['income_cents']==1000


def test_personal_split_count_and_amount_keeps_refund_ambiguity():
    body=('起始日期:[2026-07-22 00:00:00] 终止日期:[2026-07-28 22:42:27]\n'
        '交易号,交易创建时间,类型,金额（元）,收/支\n'
        '10001,2026-07-23 09:00:00,即时到账交易,10.00,收入\n'
        '10002,2026-07-23 09:01:00,即时到账交易,3.00,支出\n'
        '10002_R100,2026-07-23 09:02:00,即时到账交易,1.00,不计收支\n'
        '10003,2026-07-23 09:03:00,即时到账交易,2.00,支出\n'
        '共4笔记录\n已收入:1笔,10.00元\n待收入:0笔,0.00元\n'
        '已支出:2笔,4.00元\n待支出:0笔,0.00元\n').encode()
    d=parse(body)
    assert d['controls']['row_count']==4
    assert d['controls']['income_cents']==1000
    assert d['controls']['expense_cents']==400
    assert d['measured']==dict(row_count=3,income_cents=1000,expense_cents=500)
    assert 'invalid_original_row:5' in d['issues']
    assert 'original_control_mismatch:expense_cents' in d['issues']
    assert not d['ok']


@pytest.mark.parametrize('first,last',[
    ('2026031210002001830251525889|20260907710172088302', 'vouchercore|2026090700073032836300U8QTMP'),
    ('10001_Rrefund', 'F-capital-general-C-CG626090710162070571'),
])
def test_composite_business_ids_at_both_boundaries_are_not_omitted(first,last):
    body=enterprise().replace(b'1,10001,',f'1,{first},'.encode()).replace(b'2,10001,',f'2,{last},'.encode())
    result=parse(body)
    assert [r['transaction_no'] for r in result['rows']]==[first,last]
    assert result['measured']==dict(row_count=2,income_cents=1000,expense_cents=300)
    assert not any(i.startswith('original_control_mismatch') for i in result['issues'])


@pytest.mark.parametrize('before,after',[
    (b'1,10001,',b'1,,') ,
    (b'1,10001,2026-10-15 09:00:00',b'1,alpha,invalid-date'),
    (b'2,10001,',b'2,=bad,') ,
])
def test_invalid_boundary_row_remains_in_validation(before,after):
    result=parse(enterprise().replace(before,after))
    assert result['layout']['data_start']==4
    assert result['layout']['data_end']==5
    assert any(i.startswith('invalid_original_row:') for i in result['issues'])
    assert 'original_control_mismatch:row_count' in result['issues']
