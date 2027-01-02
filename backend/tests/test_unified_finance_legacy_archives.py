from copy import deepcopy
import hashlib
import io
import zipfile

import pytest

from app.services import unified_finance_period_control as pc
from app.services.unified_finance_source import build_snapshot


@pytest.mark.parametrize("case", ["exact", "duplicate", "other_key", "other_source", "time", "merchant",
                                  "expense", "other_type", "other_order", "already_correct"])
def test_verified_time_follows_only_the_original_payment_mirror(case):
    from tests.test_unified_finance_order_rules import _base_raw, _order
    from app.services.unified_finance_platform_extras import statement_key
    oid = "202607109001"
    raw = _base_raw([_order(oid, paid_amount="2766.94", refund_amount="2796.94")])
    tables = raw["tables"]
    docs, _ = fixture()
    tables["imported_files"] = docs["imported_files"]
    original = "2026-07-31T18:11:09+08:00"
    stored = "2026-08-01T02:11:09+08:00"
    flow = dict(id=1, account="企业号", transaction_type="交易付款", reconciliation_type="customer_payment",
                transaction_time=stored, amount="2796.94", balance="3000.00", platform_order_no=oid,
                related_order_no="T200P"+oid, transaction_no="10001")
    if case == "merchant":
        flow["related_order_no"] = "T200P9999"
    tables["alipay_flows"] = [flow, dict(flow, id=2, transaction_type="交易退款", reconciliation_type="refund",
        transaction_time="2026-08-04T10:00:00+08:00", amount="-2796.94", balance="203.06")]
    line = dict(id=10, order_no=oid, source="alipay", pay_no=statement_key(flow), entry_type="交易付款",
                income="2796.94", expense="0.00", settle_time=stored)
    line.update({"other_key":dict(pay_no="ali:wrong"), "other_source":dict(source="statement"),
                 "time":dict(settle_time=stored.replace("09+", "10+")), "expense":dict(expense="0.01"),
                 "other_type":dict(entry_type="交易分账"), "other_order":dict(order_no="9999"),
                 "already_correct":dict(settle_time=original)}.get(case, {}))
    tables["order_settlements"] = [line]
    if case == "duplicate":
        tables["order_settlements"].append(dict(line, id=11))
    identity = next(key for key, rows in pc._enterprise_keys(tables).items() if rows == [flow])
    proof = dict(bindings=[[1, tables["imported_files"][0]["file_hash"], 2,
                            tables["imported_files"][1]["file_hash"]]],
                 dates=[[1, pc.digest(identity), stored, original, 1, 6]])
    evidence = dict(schema="panse.phone-repayment-evidence.v1", enterprise_archive=dict(proof, digest=pc.digest(proof)))
    before = deepcopy(tables)
    snap = build_snapshot(source=raw, as_of="2026-08-31", cash_direction_evidence=evidence)
    assert snap["tables"] == before == tables
    decisions = [r for r in snap["normalized"]["manual_decisions"]
                 if r.get("decision") == "verified_refunded_gross_overrides_legacy_paid"]
    expected = case in ("exact", "already_correct")
    assert len(decisions) == int(expected)
    assert any(r["code"] == "refund_exceeds_receipt" for r in snap["normalized"]["gaps"]) != expected
    assert build_snapshot(source=snap)["normalized"]["manual_decisions"] == snap["normalized"]["manual_decisions"]


def archive(tag, day, bad_sum=False):
    data = (f'#支付宝账务明细查询\n#账号：[{tag}]\n'
            f'起始时间:2026-{day} 00:00:00\n结束时间:2026-{day} 23:59:59\n'
            '账务流水号,业务流水号,发生时间,收入金额(+元),支出金额(-元),账户余额(元),业务类型\n'
            f'111,10001,2026-{day} 21:20:15,0.00,-3.00,107.00,交易分账\n'
            '共1笔\n收入合计:0.00元\n支出合计:3.00元\n')
    if bad_sum:
        data = data.replace('支出合计:3', '支出合计:4')
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('test.csv', data.encode('gb18030'))
    return out.getvalue()


def fixture(case=None):
    tag = '1'*20
    archives = {1:archive(tag,'05-31',case=='control'),2:archive('2'*20 if case=='other' else tag,'06-30')}
    if case == 'masked':
        archives[1] = archive('*'*20, '05-31')
    if case == 'conflict':
        archives[3] = archive(tag, '07-31')
    docs = [dict(kind='alipay', original_filename=f'账单_signcustomer_2026-0{i+4}.zip',
                 id=i, stored_path=i, file_hash=hashlib.sha256(content).hexdigest(),
                 row_summary=({} if i == 1 else {'account':'企业号' if i==2 else '主力号'}))
            for i,content in archives.items()]
    if case=='hash':
        docs[0]['file_hash']='b'*64
    row = dict(id=33, account='企业号', transaction_no='10001', transaction_type='交易分账',
               transaction_time='2026-06-01T05:20:15+08:00', amount='-3.00', balance='107.00')
    return dict(imported_files=docs, alipay_flows=[row]), archives


@pytest.mark.parametrize('case', ['masked','hash','conflict','other','control'])
def test_unauthenticated_legacy_header_is_never_assigned(case):
    tables, archives = fixture(case)
    assert not pc.legacy_enterprise_archives(tables, archives.__getitem__)


@pytest.mark.parametrize('field,value', [('amount','3'),('balance',None),('transaction_type','交易付款'),
    ('account','主力号'),('transaction_time','2026-06-01T05:20:16+08:00'),('transaction_no','10002')])
def test_no_fuzzy_time_match(field,value):
    tables, archives = fixture()
    tables['alipay_flows'][0][field] = value
    assert pc.legacy_enterprise_archives(tables, archives.__getitem__)['dates'] == []


def test_double_key_and_stale_date_rejected():
    tables, archives = fixture()
    proof = pc.legacy_enterprise_archives(tables, archives.__getitem__)
    assert len(proof['dates'])==1
    tables['alipay_flows'].append(dict(tables['alipay_flows'][0], id=34))
    assert not pc.legacy_enterprise_archives(tables, archives.__getitem__)['dates']
    with pytest.raises(ValueError, match='time_conflict'):
        pc.archive_time_facts(tables, dict(enterprise_archive=proof))
    proof['dates'][0][2] = None
    with pytest.raises(ValueError, match='digest'):
        pc.archive_time_facts(tables, dict(enterprise_archive=proof))


def test_archive_clock_replay_preserves_costs_raw_time_and_no_fake_close():
    tables, archives = fixture()
    before=deepcopy(tables)
    proof=pc.legacy_enterprise_archives(tables, archives.__getitem__)
    assert '1'*20 not in str(proof)
    evidence={'schema':'panse.phone-repayment-evidence.v1','enterprise_archive':proof}
    source=dict(tables=tables, settings=[], as_of='2026-06-30')
    base=build_snapshot(source=source)
    snap=build_snapshot(source=source, cash_direction_evidence=evidence)
    assert snap['financial_source_version'] != base['financial_source_version']
    assert snap['tables']==before==tables
    flow,=snap['normalized']['cash_events']
    assert flow['date']=='2026-05-31' and flow['amount_cents']==-300
    assert flow['date_basis']['original_erp_transaction_time'].startswith('2026-06-01')
    assert snap['normalized']['components']==base['normalized']['components']
    assert build_snapshot(source=snap)['normalized']['cash_events']==[flow]
    controls=pc.capture_archive_controls(snap,as_of=source['as_of'],read_archive=archives.__getitem__,months=['2026-05'])
    control=next(x for x in controls['controls'] if x['account']=='企业号')
    assert not control['ok'] and control['fragment_check']['matched_rows']==1
    archives[1] = archives[2]
    with pytest.raises(ValueError,match='archive_row_changed'):
        pc.capture_archive_controls(snap,as_of=source['as_of'],read_archive=archives.__getitem__)


def test_identical_export_of_same_line_is_not_a_second_payment():
    tables, archives = fixture()
    with zipfile.ZipFile(io.BytesIO(archives[1])) as z:
        content=z.read('test.csv')
    archives[3]=content
    tables['imported_files'].append(dict(id=3, stored_path=3, original_filename='企业号_资金明细_2026-05.csv',
        kind='alipay',file_hash=hashlib.sha256(content).hexdigest()))
    proof=pc.legacy_enterprise_archives(tables, archives.__getitem__)
    assert len(proof['bindings'])==2 and len(proof['dates'])==1
    archives[3]=content.replace(b'21:20:15',b'21:21:15')
    tables['imported_files'][-1]['file_hash']=hashlib.sha256(archives[3]).hexdigest()
    assert not pc.legacy_enterprise_archives(tables, archives.__getitem__)['dates']


@pytest.mark.parametrize('kind,value,account,valid', [
    ('账户开户','0.00','企业号',True), ('交易付款','0.00','企业号',False),
    ('账户开户','0.01','企业号',False), ('账户开户','0.00','主力号',False)])
def test_account_opening_counts_only_on_zero_original_ledger_row(kind,value,account,valid):
    content=('起始时间:2026-03-01 00:00:00\n结束时间:2026-03-31 23:59:59\n'
        '账务流水号,业务流水号,发生时间,收入金额(+元),支出金额(-元),账户余额(元),业务类型\n'
        f'123456789012345,,2026-03-12 18:17:39,{value},0.00,0.00,{kind}\n'
        '共1笔\n收入合计:0.00元\n支出合计:0.00元\n期初余额:0.00元\n期末余额:0.00元').encode()
    doc=pc.auto_statement_evidence(content, filename='opening.csv',
        expected_sha256=hashlib.sha256(content).hexdigest(),account=account)
    assert doc['ok'] is valid
    if valid:
        assert doc['rows'][0]['opening_marker']
        result=pc.reconcile_account_month(account=account,month='2026-03',documents=[doc],cash_rows=[])
        assert result['ok'] and not result['cash_ids'] and result['erp_controls']['row_count']==0


@pytest.mark.parametrize('case', ['missing','arrived','other','duplicate','mismatch','merchant','classified','new_mask'])
def test_masked_recipient_matches_are_only_review_hints(case):
    from app.services.unified_finance_source import _pending_owned_transfers
    from app.services.unified_finance_classification import outflow_audit
    row = dict(id=1, account='企业号',transaction_no='1'*32,transaction_type='其它',
        amount='-300.00',remark='转账',balance='100',transaction_time='2026-10-20T10:00:00+08:00')
    receipt = dict(row,id=2,account='主力号',amount='300',reconciliation_type='internal_transfer')
    new = dict(row,id=3,transaction_no='2'*32,transaction_time='2026-11-21T10:00:00+08:00')
    rows = [row,receipt,new]
    if case=='arrived':
        rows.append(dict(receipt,id=4,transaction_no=new['transaction_no']))
    if case=='merchant':
        new['related_order_no']='merchant'
    if case=='other':
        receipt['account']='其他'
    if case=='duplicate':
        rows.append(dict(receipt,id=4))
    if case=='mismatch':
        receipt['amount']='299'
    if case=='classified':
        new['reconciliation_type']='factory'
    mask = '**某(100******12)'
    hints=_pending_owned_transfers(rows,{1:mask,3:mask if case!='new_mask' else mask.replace('12','34')})
    if case!='missing':
        assert hints=={}
        return
    assert list(hints)==[3] and mask not in str(hints)
    new['possible_transfer']=hints[3]
    snap=build_snapshot(source=dict(tables={'alipay_flows':rows},settings=[],as_of='2026-12-01'))
    event=next(e for e in snap['normalized']['cash_events'] if e['id']=='alipay:3')
    assert event['kind']=='unclassified' and not event.get('transfer_id')
    audit,_=outflow_audit(snap['normalized'],{'datasets':{}})
    target=next(r for r in audit if r['id']==event['id'])
    assert '疑似转给主力号' in target['treatment'] and target['pending_cents']==30000 and target['needs_review']
    assert target['noncost_cents']==target['allocated_cents']==0
