from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.api.orders import factory_production, update_production, ProductionPatch
from app.models.import_file import ImportedFile
from app.services import order_flags as flags
from app.services import order_line_delivery_service as lines
from app.services import order_sheet_archive_service as sheets
from app.services import factory_dispatch_feishu_service as dispatch
from app.services import settings_service
from tests.test_order_line_factory_delivery_0812 import _order, _line, _feishu
from tests.test_factory_dispatch_field_contract import mock_remote


@pytest.mark.parametrize('fields,held', [
    ({'platform_remark_tags': '延迟等通知'}, True),
    ({'platform_remark_tags': '待通知'}, True),
    ({'seller_memo': '延迟等通知'}, True),
    ({'platform_remark_tags': '延迟等通知', 'factory_no': 937}, True),
    ({'platform_remark_tags': '延迟等通知', 'seller_memo': '已通知'}, True),
    ({'platform_remark_tags': '延迟等通知', 'seller_memo': '可以发货'}, True),
    ({'platform_remark_tags': '延迟等通知', 'seller_memo': '未开始制作'}, True),
    ({'platform_remark_tags': '延迟等通知', 'seller_memo': '开始制作'}, False),
    ({'platform_remark_tags': '延迟等通知', 'seller_memo': '可以制作'}, False),
    ({'platform_remark_tags': '取消延迟等通知'}, False),
    ({'platform_remark_tags': '无需等通知'}, False),
    ({'platform_remark_tags': '延迟发货'}, False),
    ({'platform_remark_tags': '延迟发货', 'seller_memo': '开始制作'}, False),
    ({'seller_memo': '开始制作', 'production_note': '等通知再制单，暂不制作'}, True),
    ({'platform_remark_tags': '延迟等通知', 'customer_shipping_month': '2026-12',
      'customer_shipping_preserve_production': True, 'factory_no': 375}, False),
    ({'platform_remark_tags': '延迟等通知', 'customer_shipping_month': '2026-12',
      'customer_shipping_preserve_production': True}, True),
    ({'platform_remark_tags': '延迟等通知', 'customer_shipping_month': '2026-12',
      'customer_shipping_preserve_production': True, 'factory_no': 375,
      'production_note': '暂停生产'}, True),
    ({}, False),
])
def test_production_authority_is_independent_of_shipping_hold(fields, held):
    o = SimpleNamespace(**fields)
    assert flags.is_remote(o) is held
    assert flags.is_factory_remote(o) is held
    if flags.platform_shipping_hold(o):
        assert flags.waits_for_shipping_notice(o)
    if held:
        assert flags.factory_schedule(o)['urgency'] == 'remote'


def seed(db, *, sent=False):
    o = _order(db, 'HOLD-ORDER')
    o.platform_remark_tags = '延迟等通知'
    line = _line(db, o.order_no, 'HOLD-CHILD', '床', o.sku_code)
    line.factory_delivery_required = True
    rec = None
    if sent:
        line.factory_no = 937
        line.factory_delivery_state = 'sent'
        line.factory_delivery_key = 'original-key'
        line.factory_delivery_message_id = 'original-message'
        line.factory_delivery_sent_at = datetime.now(timezone.utc)
        rec = ImportedFile(kind='order_sheet_sent', source='test',
            original_filename='original-937.jpg', stored_path='/missing/937.jpg',
            row_summary={'order_no': o.order_no, 'line_id': line.id,
                'sub_order_no': line.sub_order_no, 'pushed': True, 'line_delivery': True,
                'factory_no_at_render': 937, 'factory_label_at_render': '畔色937单',
                'render_width': 1684, 'activated': False,
                'delivery_superseded': True,
                'delivery_superseded_reason': 'user_wait_for_production_recalled',
                'recall_verified': True, 'recalled_message_id': 'original-message'})
        db.add(rec)
    db.commit()
    return o, line, rec


def test_unapproved_tag_never_numbers_renders_or_sends(db_session, _feishu, monkeypatch):
    o, line, _ = seed(db_session)
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    monkeypatch.setattr(sheets, 'render_png', lambda *a: pytest.fail('held order must not render'))
    assert not lines.line_is_factory_eligible(db_session, line, o)
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert sheets.repush_to_factory(db_session, o.order_no)['ok'] is False
    assert line.factory_no is None and line.factory_delivery_state is None
    assert _feishu == []


def test_recalled_history_does_not_become_active_factory_identity(db_session, monkeypatch):
    o, line, rec = seed(db_session, sent=True)
    row = dispatch.build_rows(db_session)[0]
    assert row['工厂下单号'] == '远期单'
    assert row['下单分组'] == '远期单'
    assert row['订单状态'] == '等客户通知'
    assert row['交期紧急度'] == '远期单'
    assert row['发货安排'] == '之后发货（等通知）'
    assert '暂不制作' in row['订单提醒']
    assert not row.get('_sheet_path')
    card = factory_production(product='', db=db_session)[0]
    assert card['status'] == 'remote' and card['order_label'] == '远期单'
    assert card['factory_no'] is None and card['factory_nos'] == []
    assert card['historical_factory_nos'] == [937]
    # Ordinary sync after the operator's precise recall cannot restore the old
    # executable label or image; unrelated manual attachments remain intact.
    records = [{'record_id': 'one', 'fields': {
        '订单号': o.order_no, '子订单号': line.sub_order_no, '工厂下单号': '畔色937单',
        '工厂下单图': [{'file_token': 'unrelated-manual-image'}], '人工备注': 'keep'}}]
    mock_remote(monkeypatch, records)
    monkeypatch.setattr(dispatch, '_attachment_value', lambda *a: pytest.fail('no old image upload'))
    result = dispatch.sync(db_session, only_order_nos={o.order_no}, include_images=True)
    assert result['ok']
    assert records[0]['fields']['工厂下单号'] == '远期单'
    assert records[0]['fields']['工厂下单图'] == [{'file_token': 'unrelated-manual-image'}]
    assert line.factory_no == 937 and line.factory_delivery_message_id == 'original-message'
    assert rec.row_summary['recall_verified'] is True


def test_explicit_activation_of_verified_recall_gets_new_number_once(db_session, _feishu):
    o, line, rec = seed(db_session, sent=True)
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    o.production_note = '开始制作'
    db_session.commit()
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 1
    assert line.factory_no == 938 and line.factory_delivery_message_id == 'img'
    assert rec.row_summary['production_released_at']
    assert rec.row_summary['factory_no_at_render'] == 937
    assert rec.row_summary['recalled_message_id'] == 'original-message'
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert _feishu == ['img-key']
    assert flags.waits_for_shipping_notice(o)


@pytest.mark.parametrize('change', [
    {'recall_verified': False}, {'delivery_superseded': False},
    {'delivery_superseded_reason': 'activated_repush'},
    {'recalled_message_id': 'other'}, {'factory_no_at_render': 936},
    {'sub_order_no': 'other'}, {'line_id': 999}, {'order_no': 'other'},
    {'production_released_at': 'already'},
])
def test_unverified_or_mismatched_old_delivery_is_never_released(db_session, _feishu, change):
    o, line, rec = seed(db_session, sent=True)
    o.production_note = '开始制作'
    rec.row_summary = {**rec.row_summary, **change}
    db_session.commit()
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert line.factory_no == 937 and line.factory_delivery_message_id == 'original-message'
    assert _feishu == []


def test_unknown_send_is_never_released_even_with_recall_metadata(db_session):
    o, line, _ = seed(db_session, sent=True)
    o.production_note = '开始制作'
    line.factory_delivery_state = 'uncertain'
    db_session.commit()
    assert not lines.release_recalled_line_for_production(db_session, line, o)
    assert line.factory_no == 937


def test_archived_numbers_stay_reserved_after_current_number_cleared(db_session):
    o, line, _ = seed(db_session, sent=True)
    o.production_note = '开始制作'
    db_session.commit()
    assert lines.release_recalled_line_for_production(db_session, line, o)
    assert line.factory_no is None
    assert lines.next_factory_no(db_session) == sheets._next_factory_no(db_session) == 938


def test_old_month_preservation_cannot_release_a_recalled_delivery(db_session):
    o, line, _ = seed(db_session, sent=True)
    o.factory_no = 937
    o.customer_shipping_month = '2026-12'
    o.customer_shipping_preserve_production = True
    o.is_customer_delayed = True
    db_session.commit()
    assert flags.is_activated(o)  # Existing production may ordinarily continue.
    assert not lines.release_recalled_line_for_production(db_session, line, o)
    assert line.factory_delivery_message_id == 'original-message'


def test_existing_production_editor_replaces_real_hold_note_before_reactivation(db_session, _feishu):
    o, line, rec = seed(db_session, sent=True)
    o.is_remote_ship = True
    original_note = '等通知再制单，暂不制作。原畔色937单提前推送已按用户要求撤回，等待用户明确通知后再制单。'
    o.production_note = original_note
    db_session.commit()
    settings_service.set_value(db_session, 'feishu_push_chat_id', 'isolated-fake-chat')
    # Appending contradictory text cannot silently remove the explicit stop.
    update_production(o.id, ProductionPatch(production_note=original_note+'开始制作'), db_session)
    assert flags.is_remote(o)
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    # Existing editor PATCH replaces the full note; an explicit new decision
    # removes obsolete stop instructions and retains the shipping restriction.
    note = '开始制作；原937已撤回，以新号为准；发货仍等通知'
    update_production(o.id, ProductionPatch(production_note=note), db_session)
    assert o.production_note == note and not flags.is_remote(o)
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 1
    assert line.factory_no == 938
    assert rec.row_summary['factory_no_at_render'] == 937
    assert sheets.reconcile_order_line_delivery(db_session)['pushed'] == 0
    assert _feishu == ['img-key']
