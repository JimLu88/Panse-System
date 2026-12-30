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
