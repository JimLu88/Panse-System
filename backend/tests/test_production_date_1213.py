from datetime import date
from types import SimpleNamespace

import pytest

from app.services import order_flags as flags, order_line_delivery_service as lines
from app.services import order_sheet_archive_service as sheets, settings_service
from tests.test_order_line_factory_delivery_0812 import _feishu
from tests.test_platform_production_hold_1208 import seed

ORDERED = date(2026, 12, 12)
START = date(2027, 1, 1)
NOTE = '延迟发货，预约 1 月 20 日发货，1月1日开始制作'


@pytest.mark.parametrize('text', [
    NOTE, '1月1日安排生产', '1 月 1 号开始做', '1月1日安排制作', '2027年1月1日开工',
    '1/1开始生产', '1月1日才可以制作', '1月1日再排产', '1.1投产',
    '2027-01-01开始制作', '生产日期：1月1日', '开工时间定在1月1号', '1月1日开料',
    '1月1日上生产', '下月1号做货', '1号安排生产', '20天后开始制作',
    '1月1日再开始制作', '1月1日，可以做', '1月1日再安排工厂生产', '1月1日可以做',
    '开工日期1月1日', '1月1日开始制作，等通知发货', '1月1号下单给工厂',
])
def test_future_is_not_permission_until_due(text):
    o = SimpleNamespace(order_date=ORDERED, seller_memo=text, platform_remark_tags='加急备货出')
    for today in [ORDERED, date(2026, 12, 31)]:
        assert flags.is_remote(o, today=today)
        assert flags.is_factory_remote(o, today=today)
        assert not flags.is_activated(o, today=today)
        assert flags.factory_schedule(o, today=today)['urgency'] == 'remote'
    assert flags.is_activated(o, today=START)
    assert not flags.is_remote(o, today=START)
    assert not flags.is_factory_remote(o, today=START)


def test_shipping_date_is_separate_and_rolls_over():
    o = SimpleNamespace(order_date=ORDERED, seller_memo=NOTE)
    assert flags.factory_schedule(o, today=START)['effective_deadline'] == date(2027, 1, 20)
    assert flags.waits_for_shipping_notice(o)
    o.seller_memo = '现在开始制作，1月20日发货'
    assert not flags.is_remote(o, today=ORDERED)
    assert flags.factory_schedule(o, today=ORDERED)['effective_deadline'] == date(2027, 1, 20)


@pytest.mark.parametrize('note', [
    '等客户通知后再开始制作', '待确认再安排生产', '暂不安排生产', '春节后开始制作',
    '2月30日开始生产', '1月1日开工，2月3号开始制作', '暂不制作，1月1日开始制作', '等通知，1月1日开始制作', '确认后再开始制作',
    '延迟制作', '1月1日开始制作，待客户确认', '1月1日开始制作，等通知再制单',
])
def test_ambiguous_or_manual_hold_stays_blocked(note):
    o = SimpleNamespace(order_date=ORDERED, production_note=note)
    assert flags.is_remote(o, today=date(2027, 3, 1))
    assert not flags.is_activated(o, today=date(2027, 3, 1))


def test_real_note_blocks_and_only_sends_once_on_start(db_session, monkeypatch, _feishu):
    class Clock(date):
        current = ORDERED
        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(flags, 'date', Clock)
    o, line, _ = seed(db_session)
    o.order_date, o.seller_memo, o.platform_remark_tags = ORDERED, NOTE, '加急备货出'
    db_session.commit()
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    assert not lines.line_is_factory_eligible(db_session, line, o)
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert line.factory_no is None and not _feishu
    Clock.current = START
    assert lines.line_is_factory_eligible(db_session, line, o)
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 1
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert _feishu == ['img-key']
    assert o.seller_memo == NOTE


def test_dates_cannot_move_from_another_field_or_authorize_earlier_start():
    o = SimpleNamespace(order_date=ORDERED, production_note="1月8日", seller_memo="开始制作")
    assert flags.is_activated(o, today=ORDERED)
    o.production_note = "1月8日安排生产"
    assert flags.is_remote(o, today=ORDERED)
    o.production_note = "收到客户通知后再开始制作"
    assert flags.is_remote(o, today=ORDERED)
    o.production_note = "已收到客户通知开始制作"
    assert flags.is_activated(o, today=ORDERED)


@pytest.mark.parametrize("column", ["remark", "seller_memo", "buyer_message", "production_note"])
def test_all_note_sources_and_explicit_year(column):
    o = SimpleNamespace(order_date=ORDERED, **{column: '2027年1月1日开始制作，2027年1月20日发货'})
    assert not flags.is_activated(o, today=ORDERED)
    assert flags.is_remote(o, today=ORDERED)
    assert flags.is_activated(o, today=START)
    assert flags.factory_schedule(o, today=START)['effective_deadline'] == date(2027, 1, 20)


def test_dates_in_notes_never_bypass_manual_block_or_unknown_delivery(db_session, _feishu):
    o, line, _ = seed(db_session)
    o.seller_memo = '2026年1月1日开始制作'
    o.production_note = '暂停生产'
    o.platform_remark_tags = None
    db_session.commit()
    assert not flags.is_activated(o, today=START)
    assert flags.is_remote(o, today=START)
    o.production_note = None
    line.factory_delivery_state = 'uncertain'
    db_session.commit()
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert not _feishu and line.factory_no is None

def test_shipping_phrase_is_not_a_future_start_or_release_for_waiting_tag():
    o = SimpleNamespace(order_date=ORDERED, seller_memo="延迟发货，2027年1月20日，开始制作")
    assert flags.is_activated(o, today=ORDERED)
    o.seller_memo = "1月1日可以做，1月20日发出"
    o.platform_remark_tags = "延迟等通知"
    assert flags.is_remote(o, today=START)
    assert not flags.is_activated(o, today=START)


def test_after_day_and_relative_date_with_no_base():
    o = SimpleNamespace(order_date=ORDERED, remark="1月1日以后再生产")
    assert flags.is_remote(o, today=START)
    assert flags.is_activated(o, today=date(2027, 1, 2))
    assert not flags.is_activated_text("明天开始制作", today=START)
    assert flags.is_activated_text("2027年1月1日开始制作", today=START)


def test_real_note_board_and_feishu_hold(db_session, monkeypatch):
    from app.api.orders import factory_production
    from app.services import factory_dispatch_feishu_service as dispatch
    o, line, _ = seed(db_session)
    o.order_date, o.seller_memo, o.platform_remark_tags = ORDERED, NOTE, '加急备货出'
    db_session.commit()
    class Clock(date):
        @classmethod
        def today(cls):
            return ORDERED
    monkeypatch.setattr(flags, "date", Clock)
    row = dispatch.build_rows(db_session)[0]
    card = factory_production(product='', db=db_session)[0]
    assert row["下单分组"] == "远期单" and not row.get("_sheet_path")
    assert card["status"] == "remote" and not card["factory_no"]
