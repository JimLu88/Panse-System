from datetime import datetime, timedelta, timezone

import pytest

from app.api import web_agent


@pytest.mark.parametrize('representation', ['legacy_cn', 'cn_offset', 'utc'])
@pytest.mark.parametrize('age,expected', [(0.25, 'fresh'), (1.5, 'due'), (3, 'stale')])
def test_freshness_accepts_mixed_receipt_timezones(representation, age, expected):
    stamp = datetime.now(timezone.utc) - timedelta(days=age)
    if representation != 'utc':
        stamp = stamp.astimezone(timezone(timedelta(hours=8)))
    if representation == 'legacy_cn':
        stamp = stamp.replace(tzinfo=None)
    value = stamp.isoformat()
    result = web_agent._freshness({'flow': value}, 'flow', 1)
    assert result['status'] == expected
    assert result['last_success'] == value


@pytest.mark.parametrize('value', [None, '', 'not-a-date', {'invalid': True}])
def test_bad_freshness_receipt_does_not_hide_history_progress(value):
    assert web_agent._freshness({'flow': value}, 'flow', 1)['status'] == 'missing'
