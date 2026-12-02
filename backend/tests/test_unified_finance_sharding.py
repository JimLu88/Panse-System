from copy import deepcopy

import pytest

from app.services.unified_finance_rolling import RollingShadowFeishu, ownership
from app.services.unified_finance_sharding import plan_table, parts_for, routing, split_rows, append_logical, read_union


SPEC = {'key': 'orders', 'name': '订单核对', 'base_key': 'finance',
        'fields': [{'field_name': '记录编号', 'type': 1}, {'field_name': '批次', 'type': 1}]}


def row(identity, batch=1):
    return {'记录编号': f'{batch}:orders:{identity}', '批次': str(batch), '金额': identity, '你的备注': ''}


class Remote(RollingShadowFeishu):
    def __init__(self, state=None, remote=None):
        self.remote = {} if remote is None else remote
        self.saved = []; self.posts = []; self.fail_after = False; self.serial = 0
        super().__init__(None, state or {'tables': {'orders': {'table_id': 'orders', 'app_token': 'finance', 'base_key': 'finance'}}},
                         lambda state: self.saved.append(deepcopy(state)), archive_check=lambda batch: None)

    def ensure_tables(self, base, specs):
        for spec in specs:
            self.state['tables'].setdefault(spec['key'], {'table_id': spec['key'], 'app_token': base, 'base_key': base})
        self.checkpoint(self.state)

    def fields(self, key):
        return {value['field_name']: {**value, 'field_id': key + str(index)} for index, value in enumerate(SPEC['fields'])}

    def records(self, key):
        return deepcopy(list(self.remote.get(key, {}).values()))

    notes_records = records

    def request(self, method, path, **kwargs):
        physical = path.split('/tables/')[1].split('/')[0]
        target = self.remote.setdefault(physical, {})
        if method == 'GET':
            return {'total': len(target)}
        self.posts.append((physical, deepcopy(kwargs['json'])))
        response = []
        for item in kwargs['json']['records']:
            if path.endswith('/batch_create'):
                self.serial += 1
                key = f'{physical}-rec-{self.serial}'
                assert key not in target
                target[key] = {'record_id': key, 'fields': deepcopy(item['fields'])}
            else:
                key = item['record_id']
                target[key]['fields'].update(deepcopy(item['fields']))
            response.append(deepcopy(target[key]))
        if self.fail_after:
            self.fail_after = False
            raise TimeoutError('write response lost')
        return {'records': response}


def test_real_limit_32000_rows_plans_two_parts_without_moving_or_writing_rows():
    client = Remote()
    values = [row(index) for index in range(32000)]
    assert plan_table(client, SPEC, values) == ['orders', 'orders__part_002']
    split = split_rows(client, 'orders', values)
    assert [len(rows) for rows in split.values()] == [18000, 14000]
    assert not client.posts
    old_routes = routing(client, 'orders')
    restarted = Remote(deepcopy(client.saved[-1]))
    assert plan_table(restarted, SPEC, list(reversed(values))) == ['orders', 'orders__part_002']
    assert routing(restarted, 'orders') == old_routes


def test_old_notes_and_retired_identities_stay_in_their_original_part():
    client = Remote()
    plan_table(client, SPEC, [row(1), row(2)], row_limit=2)
    append_logical(client, 'orders', [row(1), row(2)])
    first_id = client._owned('orders')['rows']['orders:1']['record_id']
    client.remote['orders'][first_id]['fields']['你的备注'] = '人工核对原记录'
    values = [row(2, 2), row(3, 2)]
    plan_table(client, SPEC, values, row_limit=2)
    append_logical(client, 'orders', values)
    assert routing(client, 'orders')['orders:1'] == 'orders'
    assert client.remote['orders'][first_id]['fields']['你的备注'] == '人工核对原记录'
    assert client._owned('orders')['rows']['orders:1']['retired']
    assert len(list(read_union(client, 'orders'))) == 3


def test_unknown_create_is_read_back_on_original_part_without_replay():
    client = Remote()
    values = [row(1), row(2), row(3)]
    plan_table(client, SPEC, values, row_limit=2)
    client.fail_after = True
    with pytest.raises(TimeoutError):
        append_logical(client, 'orders', values)
    restarted = Remote(deepcopy(client.saved[-1]), client.remote)
    plan_table(restarted, SPEC, values, row_limit=2)
    append_logical(restarted, 'orders', values)
    assert [part for part, _ in restarted.posts] == ['orders__part_002']
    assert len(list(read_union(restarted, 'orders'))) == 3
    assert all(not restarted._owned(part)['pending'] for part in parts_for(restarted.state, 'orders'))


def test_foreign_records_count_and_pending_creates_are_reserved_conservatively():
    client = Remote()
    client.remote['orders'] = {str(index): {'record_id': str(index), 'fields': {}} for index in range(9)}
    client._owned('orders')['pending'] = {'kind': 'create', 'items': [
        {'logical_id': 'orders:1', 'after': row(1), 'batch_id': '1'},
        {'logical_id': 'orders:2', 'after': row(2), 'batch_id': '1'}]}
    plan_table(client, SPEC, [row(3)], row_limit=10)
    assert routing(client, 'orders')['orders:3'] == 'orders__part_002'
    assert not client.posts


def test_duplicate_ownership_fails_before_external_mutation():
    client = Remote()
    client.state['table_partitions'] = {'orders': ['orders', 'orders__part_002']}
    for part in parts_for(client.state, 'orders'):
        client._owned(part)['route_reservations'] = ['orders:1']
    with pytest.raises(ValueError, match='partition_identity_owned_twice'):
        plan_table(client, SPEC, [row(1)])
    assert not client.posts


def test_union_rejects_duplicate_full_identity_across_physical_tables():
    client = Remote()
    client.state['table_partitions'] = {'orders': ['orders', 'orders__part_002']}
    for part in parts_for(client.state, 'orders'):
        client.remote[part] = {'rec': {'record_id': 'rec', 'fields': row(1)}}
    with pytest.raises(ValueError, match='duplicate_partition_record_identity'):
        list(read_union(client, 'orders'))
