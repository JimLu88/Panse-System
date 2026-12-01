import csv
import importlib.util
import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.order import Order
from app.models.field_change import FieldChange

spec = importlib.util.spec_from_file_location('history_reconcile', Path(__file__).parents[2] / 'scripts/historical_order_reconcile.py')
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def report(**changes):
    row = {'订单编号': "'5120883613466173618", '订单状态': '交易成功',
           '订单创建时间': '2026-06-18 23:44:01', '店铺Id': '', '店铺名称': '畔色木作',
           '打款商家金额': '3,363.04元', '确认收货时间': '2026-08-04 19:46:06',
           '物流单号': 'No:DPK212534093813', '物流公司': '德邦快递'}
    row.update(changes)
    f = io.StringIO(); w = csv.DictWriter(f, fieldnames=row); w.writeheader(); w.writerow(row)
    return f.getvalue().encode('gb18030')


def payload(raw=None):
    return {'rows': history.parse(raw or report(), '431991266', '2026-06-01', '2026-06-30', ['畔色木作']),
            'shop_names': ['畔色木作'], 'source_sha256': 'fixture-hash',
            'observed_at': '2026-12-01T23:53:44+08:00'}


@pytest.mark.parametrize('changes,reason', [
    ({'店铺名称': '别家店'}, 'shop_mismatch'),
    ({'店铺Id': '123'}, 'shop_mismatch'),
    ({'订单编号': '5.120883E+18'}, 'invalid_or_duplicate_order'),
    ({'订单创建时间': '2026-07-01'}, 'date_outside_scope'),
    ({'订单状态': '未知'}, 'unknown_status'),
    ({'打款商家金额': '-1.00元'}, 'invalid_amount'),
    ({'物流单号': 'No:5120883613466173618'}, 'order_id_is_not_tracking'),
])
def test_reject_unsafe_source(changes, reason):
    with pytest.raises(ValueError, match=reason):
        payload(report(**changes))


def test_gbk_quoted_identity_and_amount():
    r = payload()['rows'][0]
    assert r['order_no'] == '5120883613466173618'
    assert r['shop_received_amount'] == '3363.04'
    assert r['customer_confirmed_date'] == '2026-08-04'


def test_remote_module_is_compilable_without_cli():
    from app.services import historical_order_reconcile as core
    source = Path(core.__file__).read_text(encoding='utf-8')
    compile(source, '<remote>', 'exec')
    assert 'def reconcile(' in source


def seed(db):
    o = Order(order_no='5120883613466173618', platform='淘宝', shop='畔色木作',
              order_date=date(2026, 6, 18), status='paid', qty=3,
              paid_amount=Decimal('3363.04'), refund_amount=Decimal('10'), actual_cost=Decimal('1234'))
    db.add(o); db.commit()
    return o


def test_preview_apply_and_repeat(db_session):
    db = db_session; o = seed(db); p = payload()
    preview = history.reconcile_in_session(db, p)
    assert o.status == 'paid' and o.shop_received_amount is None
    result = history.reconcile_in_session(db, p, True, preview)
    db.commit()
    assert result['changed_orders'] == 1
    assert o.status == 'signed' and o.shop_received_amount == Decimal('3363.04')
    assert o.customer_confirmed_date == date(2026, 8, 4)
    assert o.tracking_no == 'DPK212534093813'
    assert (o.paid_amount, o.refund_amount, o.actual_cost, o.qty) == (Decimal('3363.04'), Decimal('10'), Decimal('1234'), 3)
    assert len(db.scalars(select(Order)).all()) == 1
    assert all(x.source == 'import' for x in db.scalars(select(FieldChange)).all())
    assert history.reconcile_in_session(db, p)['changed_orders'] == 0


def test_financial_lock_does_not_freeze_later_official_status(db_session):
    db = db_session; o = seed(db)
    db.add(FieldChange(table_name='orders', row_pk=o.order_no, field='paid_amount', source='manual'))
    db.commit(); p = payload(); preview = history.reconcile_in_session(db, p)
    history.reconcile_in_session(db, p, True, preview)
    assert o.status == 'signed' and o.shop_received_amount is None
    assert o.customer_confirmed_date == date(2026, 8, 4)
    assert sum(x['reason'] == 'human_locked' for x in preview['held']) == 1


def test_explicit_human_aftersales_decision_preserved(db_session):
    db = db_session; o = seed(db); o.status = 'aftersales'
    db.add(FieldChange(table_name='orders', row_pk=o.order_no, field='status', source='manual'))
    db.commit(); p = payload(); preview = history.reconcile_in_session(db, p)
    history.reconcile_in_session(db, p, True, preview)
    assert o.status == 'aftersales' and o.shop_received_amount is None
    assert sum(x['reason'] == 'human_locked' for x in preview['held']) == 2


def test_existing_net_amount_and_tracking_preserved(db_session):
    db = db_session; o = seed(db); o.shop_received_amount = Decimal('3275.60'); o.tracking_no = 'old'
    db.commit(); p = payload(); preview = history.reconcile_in_session(db, p)
    history.reconcile_in_session(db, p, True, preview)
    assert o.shop_received_amount == Decimal('3275.60') and o.tracking_no == 'old'
    assert any(x['field'] == 'shop_received_amount' for x in preview['held'])


def test_concurrent_change_aborts_before_any_write(db_session):
    db = db_session; o = seed(db); p = payload(); preview = history.reconcile_in_session(db, p)
    o.status = 'shipped'; db.commit()
    with pytest.raises(ValueError, match='preview_changed'):
        history.reconcile_in_session(db, p, True, preview)
    assert o.shop_received_amount is None


def test_missing_order_never_created(db_session):
    p = payload(); preview = history.reconcile_in_session(db_session, p)
    history.reconcile_in_session(db_session, p, True, preview)
    assert not db_session.scalars(select(Order)).all()
    assert preview['held'][0]['reason'] == 'missing_order_no_auto_create'


@pytest.mark.parametrize('field,value,reason', [('shop', '别家', 'erp_shop_mismatch'), ('order_date', date(2026, 6, 19), 'order_date_mismatch')])
def test_identity_conflict_held(db_session, field, value, reason):
    o = seed(db_session); setattr(o, field, value); db_session.commit()
    result = history.reconcile_in_session(db_session, payload())
    assert result['changed_orders'] == 0 and result['held'][0]['reason'] == reason
