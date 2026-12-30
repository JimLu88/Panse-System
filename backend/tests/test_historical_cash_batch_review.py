"""Cash proof for historical batches only. No booking, trading, or new payment links."""
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.models.finance import AlipayFlow, RefillRecord
from app.services import reconciliation_service as rs


def case(db):
    day = date(2026, 10, 15)
    rows = [RefillRecord(order_no=str(n), refill_date=day, order_amount=amt, commission=fee,
                         created_at=datetime(2026, 10, 17, 10, n))
            for n, (amt, fee) in enumerate(((90, 15), (80, 10)))]
    flows = [AlipayFlow(account="主力号", transaction_no=f"ref-{n}",
                        transaction_time=datetime(2026, 10, 17, 11, n),
                        counterparty="晶晶" if n < 2 else rs._ALT_REFILL_PAYEES[0],
                        amount=-amt, remark=note, reconciliation_status="open",
                        reconciliation_type="refill_transfer")
             for n, (amt, note) in enumerate(((90, "10.15-b流水"), (15, "10.15-Y"),
                                              (10, "经营码交易"), (80, "经营码交易"),
                                              (12, "经营码交易"), (51, "经营码交易")))]
    db.add_all(rows + flows)
    db.flush()
    return rows, flows


def audit(db):
    return {r.key: r for r in rs.run_refill_transfer(db, record_exceptions=False).diffs}


def test_multiple_payments_same_day_reconcile_once_read_only(db_session):
    db = db_session
    rows, flows = case(db)
    a = audit(db)
    assert a["2026-10-15-订单额"].actual == Decimal("170")
    assert a["2026-10-15-佣金"].actual == Decimal("25")
    assert all(r.diff == 0 for r in a.values())
    assert rs._refill_commission_paid_by_month(db, None, None) == {"2026-10": Decimal(25)}
    assert rs._refill_commission_paid_by_month(db, date(2026, 10, 16), None) == {}
    assert rs.reclassify_alternate_refill_transfers(db)["matched"] == 0
    assert not db.dirty and all(not r.alipay_flow_no for r in rows)
    assert all(f.reconciliation_status == "open" for f in flows)


@pytest.mark.parametrize("change", [
    "only_one_bucket", "missing_order", "no_fee", "partial", "duplicate", "different_account",
    "already_used", "foreign", "reversed", "refund", "duplicate_id", "overlap", "shift",
    "same_totals_other_split", "two_days", "already_linked", "two_payments", "no_number",
])
def test_reject_incomplete_or_conflicting_groups(db_session, change):
    db = db_session
    r, f = case(db)
    if change == "only_one_bucket":
        r[1].created_at = r[0].created_at
    elif change == "missing_order":
        r[1].order_no = ""
    elif change == "no_fee":
        r[1].commission = None
    elif change == "partial":
        f[3].amount = Decimal("-79.99")
    elif change == "duplicate":
        f[4].amount = f[2].amount
    elif change == "different_account":
        f[3].account = "其他"
    elif change == "already_used":
        f[2].reconciliation_status = "matched"
    elif change == "foreign":
        f[2].reconciliation_type = "parts"
    elif change == "reversed":
        f[2].amount = 10
    elif change == "refund":
        f[3].remark = "退款"
    elif change == "duplicate_id":
        f[5].transaction_no = f[3].transaction_no
    elif change == "overlap":
        r[1].order_no = r[0].order_no
    elif change == "shift":
        f[3].transaction_time = datetime(2026, 10, 14)
    elif change == "same_totals_other_split":
        r[0].order_amount, r[1].order_amount = 91, 79
    elif change == "two_days":
        db.add(RefillRecord(order_no="r2", refill_date=date(2026, 10, 13),
                            order_amount=80, commission=10))
    elif change == "already_linked":
        r[0].alipay_flow_no = f[2].transaction_no
    elif change == "two_payments":
        f[4].amount, f[5].amount = -80, -10
    else:
        f[2].transaction_no = ""
    db.flush()
    a = audit(db)
    assert a["2026-10-15-订单额"].actual == 90
    assert a["2026-10-15-佣金"].actual == 15
