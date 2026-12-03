"""Failed preparation must not strand the operational status row forever."""
from functools import partial
import json

import pytest

from app.services.unified_finance_rolling import archive_status_record
from tests.test_unified_finance_rolling import Remote, row


def status_remote(tmp_path):
    remote = Remote()
    remote.state['tables']['control_04'] = remote.state['tables']['t']
    remote.client.status_archive = partial(archive_status_record, tmp_path)
    return remote


def test_failed_batch_without_financial_archive_can_advance_status_with_durable_history(tmp_path):
    remote = status_remote(tmp_path)
    remote.client.append_records('control_04', [row(4)])
    remote.rows['r1']['fields'].update({'你的备注':'人工说明', '自建列':'保留'})
    remote.client.append_records('control_04', [row(5, 200)])
    history = list((tmp_path/'status-history').glob('*.json'))
    assert len(history) == 1 and not remote.archives
    payload = json.loads(history[0].read_text(encoding='utf-8'))
    assert payload['ownership']['batch_id'] == '4'
    assert payload['fields']['金额'] == 100
    assert '你的备注' not in payload['fields'] and '自建列' not in payload['fields']
    assert remote.rows['r1']['fields']['你的备注'] == '人工说明'
    assert remote.rows['r1']['fields']['金额'] == 200
    assert not (tmp_path/'archives'/'4.json.gz').exists()


def test_financial_rows_still_require_the_exact_financial_archive(tmp_path):
    remote = status_remote(tmp_path)
    remote.client.append_records('t', [row(4)])
    before = len(remote.calls)
    with pytest.raises(ValueError, match='archive_missing'):
        remote.client.append_records('t', [row(5)])
    assert len(remote.calls) == before
    assert not (tmp_path/'status-history').exists()


def test_unknown_status_write_recovers_only_observed_result_and_keeps_history(tmp_path):
    remote = status_remote(tmp_path)
    remote.client.append_records('control_04', [row(4)])
    remote.fail_after = True
    with pytest.raises(TimeoutError):
        remote.client.append_records('control_04', [row(5, 200)])
    assert remote.state['rolling']['control_04']['pending']
    count = len(remote.calls)
    remote.fail_after = False
    remote.client.append_records('control_04', [row(5, 200)])
    assert len(remote.calls) == count
    assert len(list((tmp_path/'status-history').glob('*.json'))) == 1


def test_history_corruption_prevents_replaying_unobserved_status_write(tmp_path):
    remote = status_remote(tmp_path)
    remote.client.append_records('control_04', [row(4)])
    remote.fail_before = True
    with pytest.raises(TimeoutError):
        remote.client.append_records('control_04', [row(5)])
    path = next((tmp_path/'status-history').glob('*.json'))
    path.write_text('{}', encoding='utf-8')
    # Direct archive verification refuses corruption, and the rolling caller
    # retains the unresolved write instead of replaying its PATCH.
    prior = remote.state['rolling']['control_04']['rows']['one']
    with pytest.raises(ValueError, match='status_history_changed'):
        archive_status_record(tmp_path, prior, remote.rows['r1'])
    count = len(remote.calls)
    remote.fail_before = False
    with pytest.raises(ValueError, match='rolling_update_unknown_readback_required'):
        remote.client.append_records('control_04', [row(5)])
    assert len(remote.calls) == count


def test_modified_status_is_rejected_before_archiving_or_overwrite(tmp_path):
    remote = status_remote(tmp_path)
    remote.client.append_records('control_04', [row(4)])
    remote.rows['r1']['fields']['金额'] = 999
    with pytest.raises(ValueError, match='rolling_controlled_value_changed'):
        remote.client.append_records('control_04', [row(5)])
    assert not (tmp_path/'status-history').exists()
