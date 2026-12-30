"""Verify historical settlement evidence without changing cash or order dates."""
from datetime import date, datetime
from decimal import Decimal
import pytest
from app.models.order import Order
from app.models.finance import AlipayFlow, RefillRecord
from app.services import reconciliation_service as rs


def example(db, *, single=False):
    old = date(2026,8,14)
    note = ('2026-09-03补单核查纠正：财务业务日归8月13日结算批次：源文件8.13畔色-.xlsx，'
            '匹配8.13-b流水及8.13-Y；订单主表真实下单日8月14日保持不变。')
    order = Order(order_no="A", platform="淘宝", is_refill=True, status="signed", order_date=old,
                  paid_amount=19, refund_amount=0)
    record = RefillRecord(order_no="A", refill_date=old, order_amount=19, commission=15, fee_remark=note)
    if single:
        record.fee_remark = ('2026-09-04补单批次核查纠正：财务结算批次归8月13日，匹配8.13-b流水及8.13-Y；'
                             '补本金19元，订单主表真实日期保持8月14日。')
    else:
        db.add(RefillRecord(order_no="B",refill_date=old, order_amount=24,commission=15))
    flows = [AlipayFlow(account="主力号", transaction_no=f"pay{n}",
                         transaction_time=datetime(2026,8,17,10,n), counterparty="晶晶",
                         amount=-amt, remark=tag, reconciliation_status="open",
                         reconciliation_type="refill_transfer" if "Y" in tag else "refill_compensation")
             for n,(amt,tag) in enumerate([(19,"8.13-b流水"),(15,"8.13-Y"),(24,"8.14-b流水"),(15,"8.14-Y")][:2 if single else 4])]
    db.add_all([order,record,*flows])
    db.flush()
    return order,record,flows


@pytest.mark.parametrize("single",[True,False])
def test_reviewed_date_proves_both_legs_without_posting(db_session,single):
    db = db_session
    o,r,flows = example(db,single=single)
    result = rs.run_refill_transfer(db, record_exceptions=False)
    assert all(v.diff == 0 for v in result.diffs) and len(result.diffs)==4
    assert not db.dirty and o.order_date==r.refill_date==date(2026,8,14)
    assert flows[0].amount==-19


@pytest.mark.parametrize("bad",["no_source","wrong_year","reversed","partial","duplicate","wrong_party",
    "ambiguous","missing_fee","split","changed","missing_order","other_account","imported","not_refill",
    "cancelled","note_day","date","moved","wrong_amount","missing_flow","other_category"])
def test_keep_original_when_incomplete(db_session,bad):
    db = db_session
    o,r,f = example(db)
    if bad=="no_source":r.fee_remark="业务日8月13日"
    if bad=="wrong_year":r.fee_remark=r.fee_remark.replace("2026","2025")
    if bad=="reversed":f[1].amount=15
    if bad=="partial":f[2].amount=Decimal("-23.99")
    if bad=="duplicate":f[1].transaction_no=f[0].transaction_no
    if bad=="wrong_party":f[3].counterparty="其他"
    if bad=="ambiguous":r.fee_remark+=" 不确定"
    if bad=="missing_fee":r.commission=None
    if bad=="split":db.add(RefillRecord(order_no="A",refill_date=o.order_date,commission=0,order_amount=0))
    if bad=="changed":o.refund_amount=1
    if bad=="missing_order":db.delete(o)
    if bad=="other_account":f[0].account="其他"
    if bad=="imported":f[0].reconciliation_status="matched"
    if bad=="not_refill":o.is_refill=False
    if bad=="cancelled":o.status="cancelled"
    if bad=="note_day":r.fee_remark=r.fee_remark.replace("8.13-Y","8.14-Y")
    if bad=="date":r.fee_remark=r.fee_remark.replace("8月13日","8月32日")
    if bad=="moved":o.order_date=date(2026,8,13)
    if bad=="wrong_amount":o.paid_amount=20
    if bad=="missing_flow":db.delete(f[1])
    if bad=="other_category":f[0].reconciliation_type="parts"
    db.flush()
    diffs = {d.key:d for d in rs.run_refill_transfer(db,record_exceptions=False).diffs}
    assert diffs["2026-08-13-订单额"].diff==19
