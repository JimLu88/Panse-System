"""Reminder refresh must not invalidate money; real changes must still do so."""
from copy import deepcopy

import pytest

from app.services.unified_finance_engine import calculate, digest
from app.services.unified_finance_hash import financial_tables
from app.services.unified_finance_pipeline import financial_freshness_identity, _financial_result_identity
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_inventory import integrated_inventory_snapshot
from tests.test_unified_finance_pipeline import Adapter, run


def accessory():
    return {'id': 1, 'order_no': 'o', 'material_code': 'AC1', 'part_purchase_id': 1,
            'qty_required': '2', 'status': 'pending', 'alert_reason': 'old',
            'alert_level': 'low', 'updated_at': '2026-01-01'}


def refresh(row):
    row.update(alert_reason='daily reminder', alert_level='high', updated_at='2026-01-02')


def test_full_source_keeps_reminders_while_financial_version_stays_stable():
    raw = {'observed_at': '2026-12-03', 'tables': {'order_accessory_items': [accessory()]}, 'settings': []}
    before = build_snapshot(source=raw)
    refresh(raw['tables']['order_accessory_items'][0])
    after = build_snapshot(source=raw)
    assert before['source_version'] != after['source_version']
    assert before['financial_source_version'] == after['financial_source_version']
    assert after['tables']['order_accessory_items'][0]['alert_reason'] == 'daily reminder'
    assert financial_freshness_identity(before) == financial_freshness_identity(after)


def test_inventory_and_entire_financial_result_ignore_only_reminders_without_mutating_originals():
    raw = integrated_inventory_snapshot()
    raw['tables']['order_accessory_items'] = [accessory()]
    before_raw = deepcopy(raw)
    before = calculate(raw)
    assert raw == before_raw
    refresh(raw['tables']['order_accessory_items'][0])
    after_raw = deepcopy(raw)
    after = calculate(raw)
    assert raw == after_raw
    assert before['input_hash'] != after['input_hash']
    assert before['inventory'] == after['inventory']
    assert _financial_result_identity(before) == _financial_result_identity(after)


@pytest.mark.parametrize('field,value', [
    ('qty_required', '3'), ('part_purchase_id', 2), ('order_no', 'other'),
    ('material_code', 'AC2'), ('status', 'cancelled'), ('unknown_future_cost', 100),
    ('created_at', '2026-01-03'), ('id', 9),
])
def test_each_business_or_unknown_field_changes_financial_source(field, value):
    raw = {'observed_at': '2026-12-03', 'tables': {'order_accessory_items': [accessory()]}, 'settings': []}
    before = build_snapshot(source=raw)
    raw['tables']['order_accessory_items'][0][field] = value
    after = build_snapshot(source=raw)
    assert before['financial_source_version'] != after['financial_source_version']
    assert financial_freshness_identity(before) != financial_freshness_identity(after)


@pytest.mark.parametrize('change', ['reminder', 'quantity', 'add', 'delete'])
def test_final_pipeline_accepts_reminder_but_refuses_real_change(finance_db_session, tmp_path, change):
    raw = integrated_inventory_snapshot()
    raw['tables']['order_accessory_items'] = [accessory()]
    def effect():
        rows = raw['tables']['order_accessory_items']
        if change == 'reminder': refresh(rows[0])
        elif change == 'quantity': rows[0]['qty_required'] = '3'
        elif change == 'add': rows.append(dict(accessory(), id=2))
        else: rows.clear()
    receipt = run(finance_db_session, tmp_path, capture=lambda: deepcopy(raw),
                  adapter=Adapter(effect=effect), run_key=change, publish=True)
    assert receipt['state'] == ('published' if change == 'reminder' else 'stale_source'), receipt


def test_other_table_timestamps_and_explicit_raw_evidence_remain_strict():
    raw = integrated_inventory_snapshot()
    raw['tables']['order_accessory_items'] = [accessory()]
    raw['tables']['pricing_skus'] = [{'id': 1, 'updated_at': 'before'}]
    before = financial_tables(raw['tables'])
    changed = deepcopy(raw['tables']); changed['pricing_skus'][0]['updated_at'] = 'after'
    assert before != financial_tables(changed)
    row = raw['tables']['order_accessory_items'][0]
    raw['inventory_evidence']['event_links'].append({'source_id': 'order_accessory_items:1',
        'source_hash': digest(row), 'evidence': {'document': 'explicit exact raw row'}})
    refresh(row)
    result = calculate(raw)
    assert any(e['code'] == 'inventory_stale_or_duplicate_event_evidence' for e in result['inventory']['exceptions'])
