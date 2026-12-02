from copy import deepcopy

from app.services.unified_finance_inventory import calculate_inventory
from tests.test_unified_finance_inventory import facts, event, purchase


def test_same_day_unconfirmed_events_in_distinct_groups_remain_distinct():
    first = facts(event('r1', 'receipt', 1, '2026-01-02', purchase_id='p1'),
                  event('i1', 'issue', 1, '2026-01-02', order_id='o1'))
    second_group = {**first['groups'][0], 'id': 'g2', 'code': 'AC2'}
    first['groups'].append(second_group)
    first['openings'].append({**first['openings'][0], 'id': 'opening2', 'group_id': 'g2'})
    first['purchases'].append({**purchase('p2'), 'material_code': 'AC2'})
    first['events'].extend([
        event('r2', 'receipt', 1, '2026-01-02', purchase_id='p2', group_id='g2'),
        event('i2', 'issue', 1, '2026-01-02', order_id='o2', group_id='g2'),
    ])
    before = deepcopy(first)
    result = calculate_inventory(first)
    errors = [row for row in result['exceptions'] if row['code'] == 'inventory_event_order_unconfirmed']
    assert len(errors) == 2
    assert {row['group_id'] for row in errors} == {'g', 'g2'}
    assert len({row['id'] for row in errors}) == 2
    assert all(row['source_id'] == '2026-01-02' for row in errors)
    assert not result['can_confirm']
    assert first == before
