from datetime import date, datetime
from decimal import Decimal as D

import pytest
from openpyxl import Workbook

from app.models.finance import AlipayFlow, LogisticsBill
from app.services.bill_import_service import import_logistics_xlsx
from app.services.reconciliation_service import run_logistics_fee, verified_reconciliation_key


def _payment(db, label, amt=9880, day=datetime(2026, 11, 1)):
    db.add(AlipayFlow(account="主力号", transaction_no="fixture", transaction_time=day,
                      transaction_type="转账", amount=-amt, balance=0,
                      remark=label, reconciliation_type="logistics"))
    db.flush()


def _bill(db, m, v, carrier="甲", kind="line"):
    db.add(LogisticsBill(carrier=carrier, bill_date=date(2026, m, 9), freight_amount=v, row_type=kind))
    db.flush()


@pytest.mark.parametrize("label", ["8.9月德邦运费", "8月、9月合并", "8月和9月运费", "8/9月"])
def test_unallocated_payment_cannot_clear_either_month(db_session, label):
    _bill(db_session, 8, 4191)
    _bill(db_session, 9, 9880)
    _payment(db_session, label)
    out = run_logistics_fee(db_session, record_exceptions=False)
    assert len(out.diffs) == 2
    for diff in out.diffs:
        assert diff.diff is None and diff.actual is None and len(diff.related_records) == 1
        assert not verified_reconciliation_key(out, diff.key)


def test_bill_scope_and_later_payment(db_session):
    _bill(db_session, 9, 10)
    _bill(db_session, 9, 10, kind="summary")
    _bill(db_session, 9, 20, carrier="乙", kind="summary")
    _payment(db_session, "9月运费 9月运费", 30)
    r = run_logistics_fee(db_session, period_start=date(2026, 9, 1), period_end=date(2026, 9, 30))
    assert verified_reconciliation_key(r, "2026-09") and r.diffs[0].expected == 30


def test_no_source_is_not_zero(db_session):
    _bill(db_session, 8, 100)
    _payment(db_session, "中通9月运费", 8841)
    row = next(x for x in run_logistics_fee(db_session).diffs if x.key == "2026-09")
    assert row.actual == 8841 and row.expected is None and row.diff is None
    assert row.severity == "not_available"


def _deppon(db, credit="退货售后", total=5689, charge=None):
    book = Workbook()
    sheet = book.active
    sheet.append(["业务日期", "运单号", "收货人", "运费", None, "上楼拆包"])
    sheet.append(["2026-07-20", "10020030011", "甲", 5819, None, charge])
    sheet.append([None, None, "破损维修", -130])
    sheet.append(["2026-07-26", "10020030022", "乙", 275])
    sheet.append([None, None, None, -275, credit])
    sheet.append([None, None, None, total, "合计"])
    return import_logistics_xlsx(db, book, source_name="德邦2026年7月.xlsx")


def test_separate_credit_and_idempotent_reimport(db_session):
    r = _deppon(db_session)
    assert not r.errors and r.inserted == 4
    assert _deppon(db_session).inserted == 0
    bills = db_session.query(LogisticsBill).all()
    assert sum(b.freight_amount for b in bills) == D("5689")
    assert all(not b.order_no for b in bills if b.freight_amount < 0)


@pytest.mark.parametrize("kwargs", [{"credit": ""}, {"total": 5964}, {"charge": "拆包5"}])
def test_incomplete_document_no_writes(db_session, kwargs):
    assert _deppon(db_session, **kwargs).errors
    assert not db_session.query(LogisticsBill).count()


def test_summary_disagrees_with_detail_even_when_payment_matches(db_session):
    _bill(db_session, 9, 100)
    _bill(db_session, 9, 120, kind="summary")
    _payment(db_session, "9月运费", 100)
    r = run_logistics_fee(db_session)
    assert not verified_reconciliation_key(r, "2026-09")
    assert r.diffs[0].diff is None


def test_old_credit_reimport_uses_shipment_year_and_rejects_duplicate_rows(db_session):
    book = Workbook()
    ws = book.active
    ws.append(["业务日期", "运单号", "收货人", "运费", None])
    ws.append(["2024-07-09", "20030040050", "甲", 500])
    ws.append([None, None, None, -80, "退货售后"])
    ws.append([None, None, None, 420, "合计"])
    assert import_logistics_xlsx(db_session, book, source_name="德邦7月.xlsx").inserted == 2
    assert {r.bill_date.year for r in db_session.query(LogisticsBill)} == {2024}
    ws.insert_rows(3)
    for idx, v in enumerate(["2024-07-09", "20030040050", "甲", 500], 1):
        ws.cell(3, idx, v)
    ws.cell(5, 4, 920)
    assert import_logistics_xlsx(db_session, book, source_name="德邦7月.xlsx").errors
    assert db_session.query(LogisticsBill).count() == 2
