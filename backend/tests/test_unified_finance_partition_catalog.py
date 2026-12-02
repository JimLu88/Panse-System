from copy import deepcopy

import pytest

from app.services.unified_finance_catalog import get_catalog


def part(table):
    return {'base_id': 'finance', 'table_id': table, 'verified': True,
            'feishu_url': f'https://my.feishu.cn/base/finance?table={table}&view=current'}


def binding(view, *tables):
    return {**part('navigation'), 'partition_navigation': True, 'part_count': len(tables),
            'feishu_url': f'https://my.feishu.cn/base/finance?table=navigation&view={view}',
            'parts': [part(table) for table in tables]}


def test_shared_navigation_keeps_distinct_views_and_distinct_underlying_data():
    catalog = get_catalog({'reports_monthly': binding('monthly', 'm1', 'm2'),
                           'reports_operating': binding('operating', 'o1', 'o2'),
                           'partition_directory': part('navigation')})
    rows = {row['table_key']: row for row in catalog['tables']}
    assert rows['reports_monthly']['partition_count'] == 2
    assert rows['reports_operating']['binding_status'] == 'verified'
    assert len(catalog['directories']) == 1
    assert rows['reports_monthly']['feishu_url'] != rows['reports_operating']['feishu_url']


@pytest.mark.parametrize('change', [
    lambda value: value.update(parts=[]),
    lambda value: value.update(parts=['m1']),
    lambda value: value.update(verified=False),
    lambda value: value.update(part_count=3),
    lambda value: value.update(feishu_url='https://my.feishu.cn/base/finance?table=navigation'),
    lambda value: value.update(feishu_url='https://my.feishu.cn/base/wrong?table=navigation&view=v'),
    lambda value: value['parts'][0].update(table_id='another'),
    lambda value: value['parts'][0].update(verified=False),
    lambda value: value['parts'][0].update(feishu_url='https://example.org/base/finance?table=m1'),
])
def test_incomplete_or_mismatched_partition_evidence_is_not_a_verified_binding(change):
    value = binding('monthly', 'm1', 'm2')
    change(value)
    with pytest.raises(ValueError):
        get_catalog({'reports_monthly': value})


def test_duplicate_data_is_rejected_even_with_different_navigation_views():
    with pytest.raises(ValueError, match='共用'):
        get_catalog({'reports_monthly': binding('monthly', 'm1', 'shared'),
                     'reports_operating': binding('operating', 'o1', 'shared')})


def test_same_navigation_view_cannot_hide_a_different_logical_page():
    with pytest.raises(ValueError, match='导航视图'):
        get_catalog({'reports_monthly': binding('same', 'm1'),
                     'reports_operating': binding('same', 'o1')})


def test_navigation_table_cannot_be_bound_as_financial_data():
    with pytest.raises(ValueError, match='不能充当'):
        get_catalog({'reports_monthly': binding('monthly', 'm1'),
                     'reports_operating': part('navigation')})
