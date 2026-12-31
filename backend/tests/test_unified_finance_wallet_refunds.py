from copy import deepcopy

import pytest

from app.services import unified_finance_bridge as bridge
from app.services.unified_finance_period_control import digest
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot


def packet(refund=3000):
    tx = "2026120100000000000000000011"
    paid, back = "2026-12-01T03:00:00+08:00", "2026-12-03T03:01:00+08:00"
    one = dict(id=1, account="主力号", transaction_no=tx, transaction_time=paid,
               amount="-30", related_order_no="merchant", counterparty="vendor",
               reconciliation_status="open")
    two = dict(one,id=2,transaction_no=tx+"_123456789012",amount=str(refund/100),transaction_time=back)
    doc = dict(archive_id=5, controls={}, measured={}, statistics_formula="net", sha256='b'*64, basis="transaction_statistics", account="主力号", ok=True, rows=[
        dict(transaction_no=tx,timestamp=paid,original_amount_cents=3000,refund_cents=refund,
             direction="支出",status="交易关闭" if refund==3000 else "交易成功",fund_status="已支出"),
        dict(transaction_no=two["transaction_no"],timestamp=back,original_amount_cents=refund,
             refund_cents=0,direction="不计收支",status="退款成功",fund_status="已收入")])
    doc['evidence_hash']=digest(doc)
    src=build_snapshot(source=dict(tables=dict(alipay_flows=[one,two]),settings=[]),year=2026,as_of='2026-12-30')
    src['normalized']['master_controls']={}
    src['account_control_evidence']=dict(documents=[doc],controls=[],archive_issues=[])
    return src


@pytest.mark.parametrize('amount', [3000, 2675])
def test_wallet_refund_links_cash_without_sales(amount):
    src=packet(amount)
    old=deepcopy(src)
    ds=calculate(src)['datasets']
    assert src==old
    out,inc=ds['cash_treatment']
    assert inc['category']=='收到退款'
    assert out['pending_cents']==3000-amount and out['cleared_cents']==amount
    assert out['needs_review'] is (amount!=3000)
    pay,=ds['payments']
    assert pay['available_cents']==3000-amount and pay['refunded_cents']==amount
    assert sum(x['amount_cents'] for x in ds['cash_ledger'])==amount-3000
    assert not ds['orders'] and not ds['components']
    bridge.link_statement_refunds(old)
    bridge.link_statement_refunds(old)
    assert len(old['normalized']['payments'])==1


@pytest.mark.parametrize('case',['over','missing','dup','wrong_merchant','wrong_party','date','order','ignored',
                                 'used','reserved','budget','supplier','deposit','conflicting_doc','unverified'])
def test_uncertain_wallet_refund_does_not_clear_payment(case):
    src=packet(3100 if case=='over' else 3000)
    tbl=src['tables']
    n=src['normalized']
    docs=src['account_control_evidence']['documents']
    a,b=tbl['alipay_flows']
    if case=='missing':docs.clear()
    if case=='dup':tbl['alipay_flows'].append(dict(b,id=3))
    if case=='wrong_merchant':b['related_order_no']='other'
    if case=='wrong_party':b['counterparty']='other'
    if case=='date':b['transaction_time']='2026-12-03T03:01:01+08:00'
    if case=='order':a['platform_order_no']='sale'
    if case=='ignored':a['reconciliation_status']='ignored'
    if case=='used':tbl['after_sales']=[dict(alipay_flow_no=b['transaction_no'])]
    if case=='reserved':n['components'].append({'source_basis':{'payment_cash_id':'alipay:1'}})
    if case=='budget':n['budgets'].append({'fund_cash_event_ids':['alipay:1']})
    if case=='supplier':tbl['supplier_bill_payments']=[{'flow_id':1}]
    if case=='deposit':n['cash_events'][0]['transfer_id']='pair'
    if case=='unverified':docs[0]['ok']=False
    if case=='conflicting_doc':
        doc=deepcopy(docs[0])
        doc.pop('evidence_hash')
        doc['rows'][0]['refund_cents']=1
        docs.append(dict(doc,evidence_hash=digest(doc)))
    bridge.link_statement_refunds(src)
    assert not n['payments']


def test_original_mutation_blocks_wallet_refund():
    src=packet()
    src['account_control_evidence']['documents'][0]['rows'][0]['status']='different'
    with pytest.raises(ValueError,match='原件校验失败'):
        bridge.link_statement_refunds(src)

def assigned_packet(refund=3000, suffix='R'+'1'*28):
    src=packet(refund)
    one,two=src['tables']['alipay_flows']
    one.update(reconciliation_type='logistics',remark='P2026',transaction_type='即时到账交易')
    two.update(reconciliation_type='refund_in',remark='退款-P2026',transaction_type='即时到账交易',
               transaction_no=one['transaction_no']+'_'+suffix)
    doc,=src['account_control_evidence']['documents']
    for line,flow in zip(doc['rows'],(one,two)):
        line.update(kind='即时到账交易',transaction_no=flow['transaction_no'])
    doc.pop('evidence_hash')
    doc['evidence_hash']=digest(doc)
    result=build_snapshot(source={'tables':src['tables'],'settings':[]},year=2026,as_of='2026-12-30')
    result['normalized']['master_controls']={}
    result['account_control_evidence']=src['account_control_evidence']
    return result


@pytest.mark.parametrize('suffix',['R'+'1'*28,'1'*36,'10P'+'0'*16+'W00_'+'1'*18])
@pytest.mark.parametrize('refund',[3000,2675])
def test_pending_freight_refunds_reconcile_actual_credit_in_sheet(refund,suffix):
    from tests.test_unified_finance_formula_extensions import calculation
    from app.services.unified_finance_calculation_center import build_rows,expected_values
    src=assigned_packet(refund,suffix)
    original=deepcopy(src)
    result=calculate(src)
    assert src==original
    ds=result['datasets']
    out,inc=ds['cash_treatment']
    assert out['cleared_cents']==refund and out['pending_cents']==3000-refund
    assert out['needs_review']==(refund<3000)
    assert inc['category']=='收到退款'
    assert bool(ds['pending_clearings'])==(refund<3000)
    assert bool([x for x in result['formula_inputs']['gaps'] if x['code']=='expense_allocation_required'])==(refund<3000)
    assert not ds['components'] and not ds['orders']
    calc=calculation()
    row,=build_rows(calc,result,src)['foundation_25']
    assert row['原流水关联']=='alipay:1' and row['退款流水关联']=='alipay:2' and row['待核金额分']==3000
    expr=calc.formulas['foundation_25:复核余款分']
    for table,column in [('calculation_16','流入分'),('calculation_16','流出分'),('foundation_25','退款流水关联')]:
        assert calc.fields[table][column]['field_id'] in expr
    assert expected_values(calc,result)['foundation_25'][row['记录编号']]['复核余款分']==3000-refund
    bridge.link_statement_refunds(src)
    first=deepcopy(src)
    bridge.link_statement_refunds(src)
    assert first==src


@pytest.mark.parametrize('bad',['memo','allocation','component','category','credit','duplicate','gap','category_code',
    'merchant','signature','other_source','mismatch','refund_use','wrong_id','duplicate_doc_row','bad_suffix','referenced'])
def test_logistics_does_not_override_existing_evidence(bad):
    src=assigned_packet(suffix='BAD' if bad=='bad_suffix' else 'R'+'1'*28)
    n=src['normalized']
    one,two=src['tables']['alipay_flows']
    c,=n['period_expense_candidates']
    doc,=src['account_control_evidence']['documents']
    if bad=='memo': two['remark']='不一致'
    if bad=='allocation': n['allocations'].append(dict(payment_id='payment:alipay:1'))
    if bad=='component': n['components'].append(dict(source_basis=dict(payment_cash_id='alipay:2')))
    if bad=='category': c['category']='安装'
    if bad=='credit': n['period_expense_candidates'].append(dict(c,cash_event_id='alipay:2'))
    if bad=='duplicate': n['period_expense_candidates'].append(dict(c))
    if bad=='gap': n['gaps'].clear()
    if bad=='category_code': one['reconciliation_type']='tax'
    if bad=='merchant': one['related_order_no']=two['related_order_no']='T200P1234'
    if bad=='signature': c['amount_cents']-=1
    if bad=='other_source': c['source_id']='daily_operations:1'
    if bad=='mismatch':
        one['counterparty_account']='first'
        two['counterparty_account']='second'
        rebuilt=build_snapshot(source={'tables':src['tables'],'settings':[]},year=2026,as_of='2026-12-30')
        src['tables']=rebuilt['tables']
        assert all(r['wallet_recipient_conflict'] and 'counterparty_account' not in r for r in src['tables']['alipay_flows'])
    if bad=='refund_use': n['budgets'].append(dict(refund_cash_event_ids=['alipay:2']))
    if bad=='wrong_id': c['id']='shadow:1'
    if bad=='referenced': src['tables']['daily_operations']=[dict(alipay_flow_no=one['transaction_no'])]
    if bad=='duplicate_doc_row':
        doc['rows'].append(dict(doc['rows'][1]))
        doc.pop('evidence_hash')
        doc['evidence_hash']=digest(doc)
    old=deepcopy(src)
    bridge.link_statement_refunds(src)
    assert src==old


@pytest.mark.parametrize('end,amount,allowed',[
    ('2026-12-01T21:00:00+08:00',3000,True),('2026-12-03T03:01:00+08:00',3000,False),
    ('2026-12-01T21:00:00+08:00',3001,False),(None,3000,False)])
def test_export_before_refund_is_not_a_later_conflict(end,amount,allowed):
    src=assigned_packet(2675)
    docs=src['account_control_evidence']['documents']
    prev=deepcopy(docs[0])
    prev.update(archive_id=10,controls={'coverage_end':end},rows=[dict(prev['rows'][0],refund_cents=0,original_amount_cents=amount)])
    prev.pop('evidence_hash')
    docs.append(dict(prev,evidence_hash=digest(prev)))
    bridge.link_statement_refunds(src)
    assert bool(src['normalized']['payments'])==allowed
