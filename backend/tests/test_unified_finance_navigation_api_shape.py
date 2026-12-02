"""Real Feishu empty/null view metadata must not abort initial navigation."""
from copy import deepcopy

import pytest

from app.services.unified_finance_partition_directory import (
    NAVIGATION_STATE, CASE_DIRECTORY_KEY, prepare_case_navigation,
    case_activation_plan, activate_partition_navigation,
)
from tests.test_unified_finance_partition_notes_directory import NavigationClient


class NullableViewClient(NavigationClient):
    def __init__(self, initial):
        super().__init__(logical='control_06', count=1)
        self.initial = initial
        self.clear_filter = False

    def named_view(self, key, name):
        view = super().named_view(key, name)
        self.views[(key, name)].setdefault('property', deepcopy(self.initial))
        return view

    def request(self, method, path, **kwargs):
        response = super().request(method, path, **kwargs)
        if self.clear_filter and method == 'GET':
            response['view']['property']['filter_info'] = None
        return response


@pytest.mark.parametrize('initial', [None, {}, {'filter_info': None, 'hidden_fields': None}])
def test_new_navigation_accepts_nullable_unfiltered_view_then_reads_exact_filter(initial):
    client = NullableViewClient(initial)
    binding = prepare_case_navigation(client, 4)
    assert binding['operational']
    entry = client.state[NAVIGATION_STATE][CASE_DIRECTORY_KEY + ':control_06']
    assert entry['initialized'] and not entry.get('active')
    assert 'pending' not in entry
    proof = activate_partition_navigation(client, case_activation_plan(client, 4))
    assert proof['activated'][0]['batch_id'] == 4


def test_null_filter_readback_is_rejected_and_pending_write_is_kept():
    client = NullableViewClient({'filter_info': None})
    client.clear_filter = True
    with pytest.raises(ValueError, match='partition_directory_filter_readback_failed'):
        prepare_case_navigation(client, 4)
    entry = client.state[NAVIGATION_STATE][CASE_DIRECTORY_KEY + ':control_06']
    assert entry['pending'] and not entry.get('active')
    writes = sum(method == 'PATCH' for method, _ in client.calls)
    with pytest.raises(ValueError, match='partition_navigation_activation_unknown_readback_required'):
        prepare_case_navigation(client, 4)
    assert sum(method == 'PATCH' for method, _ in client.calls) == writes


def test_active_view_losing_filter_is_rejected_without_write():
    client = NullableViewClient(None)
    prepare_case_navigation(client, 4)
    activate_partition_navigation(client, case_activation_plan(client, 4))
    writes = sum(method == 'PATCH' for method, _ in client.calls)
    client.clear_filter = True
    with pytest.raises(ValueError, match='partition_directory_filter_readback_failed'):
        prepare_case_navigation(client, 5)
    assert sum(method == 'PATCH' for method, _ in client.calls) == writes


@pytest.mark.parametrize('initial', [[], 'invalid', 1, False])
def test_malformed_view_property_is_not_treated_as_empty(initial):
    client = NullableViewClient(initial)
    with pytest.raises(ValueError, match='partition_navigation_view_property_invalid'):
        prepare_case_navigation(client, 4)
    assert not any(method == 'PATCH' for method, _ in client.calls)
