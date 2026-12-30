"""Audit the two sides independently. No update to any sale or expense."""
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.models.order import Order, OrderDetail
from app.models.settlement import OrderSettlement
from app.services import exception_recheck_service as checks, reconciliation_service as rs

NO = "5200000000000000001"
SUB = "5200000000000000002"


def sale(db, refund=100, paid=100):
    db.add(Order(platform="淘宝", order_no=NO, paid_amount=D(paid), refund_amount=D(refund),
                 qty=1, order_date=date(2026, 4, 10), status="signed", is_refill=False))


def flow(db, amount, kind="交易付款", *, ref="T200P" + NO, tx="tx", cat="customer_payment",
         account="企业号", note="", platform=None):
    db.add(AlipayFlow(account=account, transaction_no=tx, transaction_type=kind,
                      transaction_time=datetime(2026, 5, 30, 21), amount=D(amount),
                      reconciliation_type=cat, related_order_no=ref, remark=note,
                      platform_order_no=platform))


def check(db):
    db.flush()
    r = rs.run_revenue_alipay(db, period_start=date(2026, 4, 1),
                              period_end=date(2026, 4, 30), record_exceptions=False)
    assert "verified_keys" not in asdict(r)
    return rs.verified_reconciliation_key(r, NO)


def test_refund_and_coupon_mirror_in_later_month(db_session):
    sale(db_session, 70)
    flow(db_session, 100)
    flow(db_session, -50, "交易退款", cat="refund", ref=NO + "_789")
    flow(db_session, -20, "交易退款", cat="refund", ref=NO + "_790")
    flow(db_session, 30, "交易分账", note="消费券代付资金扣回")
    assert check(db_session)


@pytest.mark.parametrize("ref,tx,expect", [(NO, "tx", True), (SUB, "tx", False), (NO, "other", False)])
def test_child_requires_ownership_original_trade_and_note(db_session, ref, tx, expect):
    sale(db_session)
    db_session.add(OrderDetail(order_no=NO, sub_order_no=SUB, source="import", amount=D(100)))
    flow(db_session, 100)
    flow(db_session, -100, "交易退款", cat="refund", ref=SUB + "_912345", tx=tx,
         note=f"售后退款-{tx}-T200P{ref}")
    assert check(db_session) is expect


@pytest.mark.parametrize("mode", ["missing", "conflicting", "duplicate", "different_gross", "different_trade"])
def test_no_false_discharge(db_session, mode):
    sale(db_session)
    flow(db_session, 98 if mode == "different_gross" else 100)
    if mode != "missing":
        flow(db_session, -98 if mode == "different_gross" else -100,
             "交易退款", cat="refund", tx="y" if mode == "different_trade" else "tx",
             platform=SUB if mode == "conflicting" else None)
    if mode == "duplicate":
        flow(db_session, -100, "交易退款", cat="refund")
    assert not check(db_session)


def test_margin_debit_is_not_a_second_refund(db_session):
    sale(db_session)
    flow(db_session, 100, cat="refund_in")
    flow(db_session, -100, "其它", cat="refund", note="保证金退款-tx-T200P" + NO)
    flow(db_session, 15, "交易分账", cat="platform_fee")
    assert check(db_session)


def test_aggregate_receipt_and_refund_only_once(db_session):
    sale(db_session)
    for typ, inc, exp in [("交易收款", 100, 0), ("交易退款(售后)", 0, 100), ("扣款", 0, 10)]:
        db_session.add(OrderSettlement(order_no=NO, pay_no=typ, source="agent", entry_type=typ,
                                       income=D(inc), expense=D(exp)))
    assert check(db_session)
    flow(db_session, 100)
    assert not check(db_session)


def test_yulibao_not_customer_money(db_session):
    sale(db_session, 0)
    flow(db_session, 100)
    flow(db_session, 280000, "其它", cat="internal_transfer", ref=SUB, note="余利宝赎回")
    db_session.flush()
    result = rs.run_revenue_alipay(db_session, record_exceptions=False)
    assert not any("兜底" in d.key for d in result.diffs)


def test_unknown_or_missing_data_cannot_autoclose(db_session, monkeypatch):
    db = db_session
    rs._record_exception(db, rule="ledger_check", key="A", diff_amount=D(1), message="test")
    db.flush()
    alert = db.query(DataException).filter_by(source_pk="ledger_check:A").one()
    for severity, key in [("not_available", "A"), ("ok", "B"), ("ok", "A")]:
        item = rs.ReconciliationDiff(key, D(0), D(1), D(1), severity, "not reconciled")
        r = rs._result("ledger_check", None, None, [item])
        assert not rs._autoclose_resolved_diffs(db, {"ledger_check": r})
        assert alert.status == "open"
    monkeypatch.setitem(rs.RULES, "ledger_check", lambda *a, **kw: 1 / 0)
    assert checks.recheck(db, alert)
    assert not checks.bulk_close_resolved(db, types=["reconciliation_diff"])
    assert alert.status == "open"


def test_aggregate_missing_reference_not_gross_proof(db_session):
    sale(db_session, 0)
    db_session.add(OrderSettlement(order_no=NO, pay_no="", source="agent",
                                   entry_type="交易收款", income=D(100), expense=D(0)))
    assert not check(db_session)


def test_mislabelled_transfer_not_order_income(db_session):
    sale(db_session, 0)
    flow(db_session, 100, cat="internal_transfer")
    assert not check(db_session)


@pytest.mark.parametrize("case", ["standalone", "mirror", "unequal", "wrong", "twice"])
def test_transferred_shop_refund_claims_whole_reference_once(db_session, case):
    sale(db_session, 40)
    txn = "2026010100000000000000000001"
    ref = NO + "_123456789012345678"
    flow(db_session, 100, "收入", tx=txn, platform=NO, account="个体户私账")
    if case != "standalone":
        flow(db_session, 97, "交易分账", tx=txn, platform=NO, note="店铺过户" + NO)
        flow(db_session, -40, "交易退款", tx=txn, ref=ref, cat="refund", platform=NO)
    for _ in range(2 if case == "twice" else 1):
        flow(db_session, -39 if case == "unequal" else -40, "退款", account="个体户私账",
             tx=txn + "*" + (SUB if case == "wrong" else ref), ref=ref, cat="refund", platform=NO)
    assert check(db_session) == (case in {"standalone", "mirror"})


@pytest.mark.parametrize('case', ['valid', 'gb', 'missing', 'hash', 'line', 'archived_refund', 'wallet_refund',
    'different_tx','buyer','amount','day','duplicate','changed_id','wrong_payee','other_order','fee','other_type',
    'duplicate_proof','wrong_account','extra_refund','missing_evidence'])
def test_split_return_needs_both_originals_and_live_tieout(db_session,monkeypatch,case):
    import hashlib
    import io
    import openpyxl
    from app.models.import_file import ImportedFile
    from app.services import import_storage

    db = db_session
    tx = '1'*28
    order = Order(platform='淘宝', order_no=NO, paid_amount=D('100'), refund_amount=D('40'),
                  qty=1, order_date=date(2026,4,10), customer_confirmed_date=date(2026,5,30),
                  refund_status='退款成功',status='signed',is_refill=False)
    db.add(order)
    flow(db,90,tx=tx,platform=NO)
    flow(db,-1,'交易分账',tx=tx,platform=NO,cat='platform_fee')
    flow(db,-30,'交易退款',tx=tx,platform=NO,cat='refund',ref=NO+'_12345')
    db.flush()
    flows=db.query(AlipayFlow).order_by(AlipayFlow.id).all()
    flows[-1].transaction_time=datetime(2026,6,1,8)
    book=openpyxl.Workbook()
    book.active.append(['子订单编号','主订单编号','支付单号','买家实付金额','退款状态','退款金额',
                        '订单状态','购买数量','确认收货时间','订单付款时间'])
    sale_row=[NO,SUB if case=='other_order' else NO,'2'*28 if case=='different_tx' else tx,
              '100','退款成功','11' if case=='archived_refund' else '10','交易成功',1,'2026-05-30','2026-04-10']
    book.active.append(sale_row)
    if case=='duplicate':
        book.active.append(sale_row)
    buf=io.BytesIO()
    book.save(buf)
    text='\n'.join(','.join(['1',tx,f.related_order_no,'item',str(f.transaction_time),
                          'B' if case=='wrong_payee' and i==2 else 'A',
                          str(max(f.amount,0)), '-32' if case=='wallet_refund' and i==2 else str(min(f.amount,0)),
                          '','',f.transaction_type]) for i,f in enumerate(flows))
    files={'taobao':buf.getvalue(),'alipay':text.encode('gb18030' if case=='gb' else 'utf-8-sig')}
    def digest(raw):
        return hashlib.sha256(raw).hexdigest()
    docs=[ImportedFile(kind=k,stored_path=k,file_hash=digest(v),size_bytes=len(v)) for k,v in files.items()]
    db.add_all(docs)
    db.flush()
    proof=dict(order_id=order.id,archive_id=docs[0].id,archive_sha256=docs[0].file_hash,
               alipay_archive_id=docs[1].id,alipay_sha256=docs[1].file_hash,line=2,
               cash_ids=[f.id for f in flows],transaction_fingerprint=digest(tx.encode()),
               gross='100',early_refund='10',receipt='90',later_refund='30',returned='40',net='60',fee_separate='1')
    if case=='line': proof['line']=3
    if case=='hash': files['taobao']+=b'!'
    if case=='amount': proof['returned']='39'
    if case=='day': flows[-1].transaction_time=datetime(2026,6,2,8)
    if case=='changed_id': proof['cash_ids']=[0,1,2]
    if case=='wrong_account': flows[-1].account='个体户私账'
    if case=='buyer': order.qty=2
    if case=='fee': flows[1].amount=D('-2')
    if case=='other_type': docs[1].kind='generic'
    if case=='extra_refund': flow(db,-1,'交易退款',tx=tx,platform=NO,cat='refund',ref=NO+'_45678')
    def read(path):
        if case=='missing': raise FileNotFoundError()
        return files[path]
    monkeypatch.setattr(import_storage,'read',read)
    if case!='missing_evidence':
        for _ in range(2 if case=='duplicate_proof' else 1):
            db.add(DataException(source_table='reconciliation',source_pk='revenue_alipay:'+NO,
                exception_type='reconciliation_diff',description='已核收退',status='resolved',
                context={'split_refund_evidence':proof}))
    assert check(db) is (case in ('valid','gb'))
