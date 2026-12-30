from copy import deepcopy
from datetime import date, datetime
from hashlib import sha256
from decimal import Decimal

import pytest

from app.services import promotion_statement as promo, unified_finance_bridge as bridge
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate


def statements():
    header = '记账时间,交易日期,收支类型,交易类型,操作金额(元),操作后余额(元),备注\n'
    ops = [
        ('2026-07-31 03:00:00','2026-07-30','支出','扣款','5.00','200.00','现金消耗扣款'),
        ('2026-08-01 03:01:00','2026-07-31','支出','扣款','10.00','190.00','现金消耗扣款'),
        ('2026-08-01 17:05:00','2026-08-01','收入','充值','30.00','220.00','支付宝在线充值')]
    docs, raw, flows = [], {}, []
    for i, d in enumerate(['2026-07-31','2026-08-01'],1):
        blob=(header+'\n'.join(','.join(row) for row in ops if row[0][:10]<=d)).encode()
        raw[str(i)]=blob
        docs.append(dict(id=i,kind='promotion',stored_path=str(i),file_hash=sha256(blob).hexdigest(),
                         size_bytes=len(blob),created_at=d+'T13:00:00+00:00'))
    for i, (ts, day, direction, op, v, _, note) in enumerate(ops,1):
        flows.append(dict(id=i,transaction_date=day,flow_type='充值' if direction=='收入' else direction,
                          amount=v,remark=op+' '+note,sync_key=f'wxt:{ts}:{v}'))
    balances=[dict(id=1,account_name=promo.ACCOUNT,remark='OCR自动读数 万相台账户总余额',closing_balance='195',
                   period_year=2026,period_month=7,as_of_date='2026-07-31'),
              dict(id=2,account_name=promo.ACCOUNT,remark='OCR自动读数 推广业务账户 万相台(元)',closing_balance='0',
                   period_year=2026,period_month=8,as_of_date='2026-08-01')]
    return docs,raw,flows,balances


def test_statement_only_not_cash_or_double_cost():
    docs,raw,flows,balances=statements()
    evidence=promo.capture(docs,flows,raw.get)
    tables=dict(promotion_flows=flows,account_balances=balances,imported_files=docs)
    original=deepcopy(tables)
    snap=build_snapshot(source=dict(tables=tables,promotion_statement_evidence=evidence),
                        as_of='2026-08-01',year=2026)
    assert build_snapshot(source=snap)['normalized']['accounts']==snap['normalized']['accounts']
    # Activate the same bridge stage as a frozen Feishu parameter batch.
    snap["normalized"]["master_controls"] = {}
    result=calculate(snap)
    ds=result['datasets']
    assert not ds['cash_events'] and not ds['cash_ledger']
    assert [(r['balance_cents'],r['available_cents'],r['kind']) for r in ds['accounts']]==[(22000,None,'restricted')]
    check,=ds['balance_checks']
    assert check['net_cents']==2000 and check['gap_cents']==0
    assert sum(r['cost_cents'] for r in result['formula_rows'] if r['component_id'].startswith('promotion:'))==1500
    fc=FormulaCalculation(None,9)
    inputs=bridge.inputs(fc,result,snap)
    assert sum(r['原流水分'] for r in inputs[bridge.LEDGER])==2000
    assert all(r['月份']=='专户核对' for r in inputs[bridge.LEDGER])
    assert len(bridge.expected(fc,result)[bridge.LEDGER])==2
    assert tables==original


@pytest.mark.parametrize('issue', ['hash','length','file','balance','date','type','duplicate','extra','manual',
                                    'amount','truncated','missing','future','conflict','row_removed','operator'])
def test_unproven_never_accepts_zero_or_invents_balance(issue):
    docs,raw,flows,balances=statements()
    if issue=='hash':docs[1]['file_hash']='0'*64
    if issue=='length':docs[1]['size_bytes']+=1
    if issue=='file':del raw['2']
    if issue=='balance':raw['2']=raw['2'].replace(b'220.00',b'220.01')
    if issue=='date':flows[1]['transaction_date']='2026-08-01'
    if issue=='type':flows[2]['flow_type']='支出'
    if issue=='duplicate':flows.append({**flows[1],'id':10})
    if issue=='extra':flows.append(dict(id=10,transaction_date='2026-08-01',flow_type='充值',amount='30'))
    if issue=='manual':balances[1]['remark']='手工'
    if issue=='amount':flows[2]['amount']='31'
    if issue=='truncated':raw['2']=raw['2'].splitlines()[0]
    if issue=='missing':flows.pop(1)
    if issue=='future':docs[1]['created_at']='2026-08-01T01:00:00+00:00'
    if issue=='conflict':raw['2']=raw['2'].replace(b'200.00',b'201.00')
    if issue=='row_removed':flows.pop()
    if issue=='operator':raw['2']=raw['2'].replace(b'30.00',b'30.0X')
    if issue in {'balance','conflict','operator','truncated'}:
        docs[1].update(file_hash=sha256(raw['2']).hexdigest(),size_bytes=len(raw['2']))
    proof=promo.capture(docs,flows,raw.get)
    assert not promo.windows(proof,balances,flows)


def test_live_ledger_matching_and_no_mutation(db_session,monkeypatch,tmp_path):
    from app.models.finance import AccountBalance
    from app.models.marketing import PromotionFlow
    from app.models.import_file import ImportedFile
    from app.services.reconciliation_service import run_ledger_check, verified_reconciliation_key
    docs,raw,flows,balances=statements()
    monkeypatch.setenv('DELIVERY_STORAGE_ROOT',str(tmp_path))
    folder=tmp_path/'imports'
    folder.mkdir()
    objects=[]
    for r in docs:
        path=folder/str(r['id'])
        path.write_bytes(raw[str(r['id'])])
        objects.append(ImportedFile(**{**r,'original_filename':'wxt.csv','stored_path':str(path),
                                      'created_at':datetime.fromisoformat(r['created_at'])}))
    for r in flows:
        objects.append(PromotionFlow(**{**r,'transaction_date':date.fromisoformat(r['transaction_date'])}))
    for r in balances:
        objects.append(AccountBalance(**{**r,'as_of_date':date.fromisoformat(r['as_of_date'])}))
    db_session.add_all(objects)
    db_session.flush()
    key=promo.ACCOUNT+' 2026-08'
    check=run_ledger_check(db_session,record_exceptions=False)
    assert verified_reconciliation_key(check,key)
    assert next(d for d in check.diffs if d.key==key).actual==Decimal('220')
    assert Decimal(objects[-1].closing_balance)==0 and not db_session.dirty
    path.write_bytes(b'invalid')
    assert not verified_reconciliation_key(run_ledger_check(db_session,record_exceptions=False),key)



def test_proof_replay_rejects_changes():
    docs,raw,flows,balances=statements()
    proof=promo.capture(docs,flows,raw.get)
    altered=deepcopy(proof)
    altered['entries'][1]['balance'] += 1
    with pytest.raises(ValueError,match='evidence_changed'):
        promo.windows(altered,balances,flows)
    flows[1]['amount']='1'
    with pytest.raises(ValueError,match='flow_changed'):
        promo.windows(proof,balances,flows)


def test_booking_preempts_screenshot_not_manual_input(db_session,monkeypatch,tmp_path):
    from app.services import agent_ingest_service as ingest
    from app.models.finance import AccountBalance
    from sqlalchemy import select
    class Day(date):
        @classmethod
        def today(cls):
            return date(2026,8,1)
    monkeypatch.setattr(ingest,"date",Day)
    monkeypatch.setattr(promo,"live_windows",lambda *a: {"2026-08-01":{"end":{
        "balance":22000,"ts":"2026-08-01 17:05:00","archive":2}}})
    path=tmp_path/"推广.png"
    assert ingest._ocr_balance_to_db(db_session,path,b"")[1]=="imported"
    balance=db_session.scalar(select(AccountBalance))
    assert balance.closing_balance==220 and balance.remark.startswith("万相台账单记账余额 ")
    balance.remark="人工核定"
    balance.closing_balance=321
    db_session.commit()
    assert ingest._ocr_balance_to_db(db_session,path,b"")[1]=="pending_read"
    assert balance.closing_balance==321


def _deposit():
    docs, raw, flows, balances = statements()
    tx = '2026080100000000000000000001'
    flows[-1]['alipay_flow_no'] = tx
    flow = dict(id=123, account='主力号', amount='-30.00', transaction_no=tx,
                transaction_time='2026-08-01T17:04:54+08:00', remark='万相台无界版扫码充值',
                counterparty='杭州阿里妈妈软件服务有限公司', reconciliation_type='promotion',
                reconciliation_status='open')
    return dict(tables=dict(alipay_flows=[flow], promotion_flows=flows,
                            imported_files=docs, account_balances=balances),
                promotion_statement_evidence=promo.capture(docs, flows, raw.get), settings=[])


def test_unique_wallet_topup_retains_cash_without_new_charge():
    src = _deposit()
    before = deepcopy(src)
    ds = calculate(build_snapshot(source=src,year=2026,as_of='2026-08-01'))['datasets']
    assert src == before
    event, = ds['cash_treatment']
    assert event['noncost_cents'] == 3000 and not event['pending_cents'] and not event['needs_review']
    assert event['amount_cents'] == -3000 and 'promotion_flows:3' in event['evidence_ids']
    assert '充值已到账' in event['treatment']
    assert not any(c['id']=='promotion:3' for c in ds['components'])
    src['tables']['promotion_flows'][-1]['alipay_flow_no']=None
    other = calculate(build_snapshot(source=src,year=2026,as_of='2026-08-01'))['datasets']
    assert other['cash_treatment'][0]['pending_cents']==3000 and ds['components']==other['components']


@pytest.mark.parametrize('case', ['no_link','wrong_link','no_file','wrong_vendor','other_order',
                                  'refund','other_use','ignored','wrong_account','ambiguous',
                                  'second_deposit','after_cutoff','wrong_date','wrong_amount','not_classified'])
def test_no_wallet_principal_credit_if_uncertain(case):
    src = _deposit()
    t = src['tables']
    proof=src['promotion_statement_evidence']
    day='2026-08-01'
    wallet=t['promotion_flows'][-1]
    row=t['alipay_flows'][0]
    if case=='no_link': wallet.pop('alipay_flow_no')
    if case=='wrong_link': wallet['alipay_flow_no']='unrelated'
    if case=='no_file': proof={}
    if case=='wrong_vendor': row['counterparty']='其他'
    if case=='other_order': row['platform_order_no']='order'
    if case=='refund': t['alipay_flows'].append(dict(row,id=222,transaction_no=row['transaction_no']+'_01',amount='30'))
    if case=='other_use': t['daily_operations']=[dict(alipay_flow_no=row['transaction_no'])]
    if case=='ignored': row['reconciliation_status']='ignored'
    if case=='wrong_account':row['account']='其他店'
    if case=='ambiguous': t['alipay_flows'].append(dict(row,id=234,transaction_no=row['transaction_no']+'9'))
    if case=='second_deposit': t['promotion_flows'].append(dict(wallet,id=4,alipay_flow_no=None))
    if case=='after_cutoff':day='2026-07-31'
    if case=='wrong_date':row['transaction_time']='2026-08-03T17:05:00+08:00'
    if case=='wrong_amount':row['amount']='-29.99'
    if case=='not_classified':row['reconciliation_type']=None
    assert not promo.verified_topups(t,proof,day)


def test_tampered_wallet_topup_evidence_rejected():
    src=_deposit()
    proof=src['promotion_statement_evidence']
    proof['entries'][-1]['delta']+=1
    with pytest.raises(ValueError,match='promotion_statement_evidence_changed'):
        promo.verified_topups(src['tables'],proof,'2026-08-01')
