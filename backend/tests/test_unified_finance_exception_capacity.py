"""Rolling exceptions retain their identity and respect both capacity limits."""
import pytest
from app.services.unified_finance_engine import _Calculation
from tests.test_unified_finance_base_capacity import remote


def test_independent_insert_does_not_retire_other_issues():
    def identities(prefix):
        calc = _Calculation({'normalized': {}})
        for i in prefix + [4, 7, 4]:
            calc.error('missing', f'order:{i}', '待核')
        return [r['id'] for r in calc.errors[-3:]]
    before = identities([])
    assert identities([2, 3]) == before
    assert len(set(before)) == 3
    assert not set(before) & {'missing:order:4:0','missing:order:7:1','missing:order:4:2'}


def source(tables=80, dashboards=0):
    client, rows, _, writes, spec = remote(tables=tables, dashboards=dashboards)
    app = client.state['bases'].pop('calculation')
    client.state['bases']['source'] = app
    keys = ['route_exceptions','route_exceptions__part_002']
    client.state['table_partitions'] = {keys[0]:keys}
    for i,k in enumerate(keys):
        rows[i]['name'] = '异常' + (' · 分表 2' if i else '')
        client.state['tables'][k] = {**app,**rows[i],'base_key':'source'}
    spec.update(key='route_exceptions__part_003',name='异常 · 分表 3')
    return client, rows, writes, spec


def test_continuation_reuses_confirmed_table_without_duplicate_creation():
    c, rows, writes, spec = source(dashboards=19)
    c.ensure_tables('source',[spec])
    assert len(rows)==81 and len(writes)==1
    c.state['table_partitions']['route_exceptions'].append(spec['key'])
    c.ensure_tables('source',[spec])
    assert len(rows)==81 and len(writes)==1


@pytest.mark.parametrize('fault', ['dashboard', 'name', 'key', 'parent', 'unconfirmed', 'budget','gap'])
def test_deny_unsafe_continuation(fault):
    c,rows,writes,spec = source(84 if fault=='budget' else 80,20 if fault=='dashboard' else 0)
    if fault == 'name':
        spec['name']='无关'
    if fault == 'key':
        spec['key']='other'
    if fault == 'parent':
        c.state['tables']['route_exceptions']['app_token']='different'
    if fault == 'unconfirmed':
        c.state['tables']['pending']={'app_token':'capacity-app','name':'pending'}
    if fault == 'gap':
        c.state['table_partitions']['route_exceptions'][1]='route_exceptions__part_009'
    with pytest.raises(ValueError,match='capacity_budget_exceeded|dashboard_limit_exceeded'):
        c.ensure_tables('source',[spec])
    assert not writes
