"""Real rolling adapter contracts with an in-memory API, never formula proof.

The remote implements schema, records and views. All rolling ownership,
partition routing, formula compilation and adapter readback run unmodified.
Expected Python values are deliberately injected as fake formula responses;
these tests cannot establish that Feishu accepts/evaluates the expressions.
"""
from collections import Counter
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.services import unified_finance_adapter as adapter_module
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_feishu import digest, field
from app.services.unified_finance_formula_extensions import KNOWN_FLAGS
from app.services.unified_finance_formulas import MAIN_KNOWN_FLAGS, UNKNOWN
from app.services.unified_finance_rolling import RollingShadowFeishu, stable_identity
from app.services.unified_finance_sharding import parts_for, routing, split_rows
from tests.test_unified_finance_engine import component, order, snapshot


class MemoryFeishuAPI:
    """Persistent fake remote state. No HTTP/client/credentials are used."""
    def __init__(self):
        self.bases = {}; self.tables = {}; self.serial = 0
        self.calls = Counter(); self.formula_values = {}; self.archived_batches = set()
        self.accept_then_timeout = None

    def identity(self, prefix):
        self.serial += 1
        return prefix + str(self.serial).zfill(12)

    def add_field(self, table, spec):
        assert not any(v['field_name'] == spec['field_name'] for v in table['fields'].values())
        value = {**deepcopy(spec), 'field_id': self.identity('fld')}
        table['fields'][value['field_id']] = value
        return deepcopy(value)

    def add_table(self, app, spec):
        identity = self.identity('tbl')
        table = {'table_id': identity, 'app_token': app, 'name': spec['name'],
                 'fields': {}, 'records': {}, 'views': {}}
        self.tables[identity] = table
        self.add_field(table, {'field_name': '多行文本', 'type': 1, 'is_primary': True})
        for column in spec.get('fields', []): self.add_field(table, column)
        return table

    def response_record(self, table_id, record):
        result = deepcopy(record)
        identity = result['fields'].get('记录编号')
        result['fields'].update(self.formula_values.get((table_id, identity), {}))
        return result

    def request(self, method, path, **kwargs):
        self.calls[(method, path.rsplit('/', 1)[-1])] += 1
        payload = kwargs.get('json', {}); params = kwargs.get('params') or {}
        pieces = path.strip('/').split('/')
        if pieces == ['bitable', 'v1', 'apps'] and method == 'POST':
            app = self.identity('app'); self.bases[app] = deepcopy(payload)
            return {'app': {'app_token': app}}
        assert pieces[:3] == ['bitable', 'v1', 'apps'], (method, path)
        app = pieces[3]
        assert app in self.bases
        if pieces[4] == 'dashboards' and method == 'GET':
            return {'items': [], 'has_more': False, 'total': 0}
        assert pieces[4] == 'tables'
        if len(pieces) == 5 and method == 'GET':
            return {'items': [{'table_id': k, 'name': t['name']} for k, t in self.tables.items() if t['app_token'] == app], 'has_more': False}
        if pieces[5] == 'batch_create' and method == 'POST':
            return {'tables': [self.add_table(app, spec) for spec in payload['tables']]}
        table_id = pieces[5]; table = self.tables[table_id]
        assert table['app_token'] == app
        if len(pieces) == 6 and method == 'PATCH':
            table['name'] = payload['name']; return {'table': deepcopy(table)}
        resource = pieces[6]
        if resource == 'fields':
            if method == 'GET': return {'items': deepcopy(list(table['fields'].values())), 'has_more': False}
            if method == 'POST': return {'field': self.add_field(table, payload)}
            if method == 'PUT':
                value = table['fields'][pieces[7]]; value.update(deepcopy(payload))
                return {'field': deepcopy(value)}
        if resource == 'views':
            if len(pieces) == 7:
                if method == 'GET': return {'items': deepcopy(list(table['views'].values())), 'has_more': False}
                if method == 'POST':
                    value = {**deepcopy(payload), 'view_id': self.identity('vew'), 'property': {}}
                    table['views'][value['view_id']] = value; return {'view': deepcopy(value)}
            value = table['views'][pieces[7]]
            if method == 'PATCH': value.update(deepcopy(payload))
            if method in ('PATCH', 'GET'): return {'view': deepcopy(value)}
        if resource == 'records':
            if method == 'GET':
                records = list(table['records'].values()); offset = int(params.get('page_token', 0))
                size = params.get('page_size', 500); page = records[offset:offset+size]
                items = [self.response_record(table_id, record) for record in page]
                if params.get('field_names'):
                    names = set(json.loads(params['field_names']))
                    for item in items: item['fields'] = {k: v for k, v in item['fields'].items() if k in names}
                more = offset+size < len(records)
                return {'items': items, 'total': len(records), 'has_more': more,
                        **({'page_token': str(offset+size)} if more else {})}
            if method == 'POST' and pieces[7] in ('batch_create', 'batch_update'):
                allowed={f['field_name'] for f in table['fields'].values()}
                for row in payload['records']:
                    assert not set(row['fields'])-allowed, ('FieldNameNotFound',set(row['fields'])-allowed)
                records = []
                for row in payload['records']:
                    if pieces[7] == 'batch_create':
                        record = {'record_id': self.identity('rec'), 'fields': deepcopy(row['fields'])}
                        table['records'][record['record_id']] = record
                    else:
                        record = table['records'][row['record_id']]
                        record['fields'].update(deepcopy(row['fields']))
                    records.append(self.response_record(table_id, record))
                if self.accept_then_timeout and self.accept_then_timeout(method, path, payload):
                    self.accept_then_timeout = None
                    raise TimeoutError('fake accepted write, response lost')
                return {'records': records}
        raise AssertionError(('unsupported_memory_api', method, path))


class MemoryRollingFeishu(RollingShadowFeishu):
    """Reusable for _plan memory benchmarks; actual rolling code is inherited."""
    def __init__(self, state=None, remote=None):
        self.remote = remote if remote is not None else MemoryFeishuAPI()
        self.checkpoint_count = 0
        super().__init__(None, state if state is not None else {}, self.save, archive_check=self.archived)

    def save(self, state):
        assert state is self.state
        self.checkpoint_count += 1

    def archived(self, batch_id):
        assert int(batch_id) in self.remote.archived_batches, 'fake previous archive was never registered'

    def request(self, method, path, **kwargs):
        assert not self._closed
        return self.remote.request(method, path, **kwargs)

    def install_fake_formula_results(self, plan):
        """Explicit test double, not a Feishu calculation/evaluation claim."""
        calc = plan['calc']
        for logical, rows in plan['expected'].items():
            routes = routing(self, logical)
            for identity, values in rows.items():
                physical = routes[identity.split(':', 1)[1]]
                table_id = self.state['tables'][physical]['table_id']
                mapped = {}
                for name, value in values.items():
                    from app.services.unified_finance_calculation_center import FIELD_SCALES
                    scale = FIELD_SCALES.get(logical,{}).get(name,1)
                    mapped[calc.actual_formula_name(logical, name)] = UNKNOWN if value is None else value / scale
                    flag = KNOWN_FLAGS.get(logical, {}).get(name) or MAIN_KNOWN_FLAGS.get(logical, {}).get(name)
                    if flag:
                        actual = calc.actual_formula_name(logical, flag)
                        if self.fields(physical).get(actual, {}).get('type') == 20:
                            mapped[actual] = int(value is not None)
                self.remote.formula_values[table_id, identity] = mapped

    def find_record(self, logical, identity):
        physical = routing(self, logical)[identity]
        owned = self.state['rolling'][physical]['rows'][identity]
        table = self.remote.tables[self.state['tables'][physical]['table_id']]
        return physical, table['records'][owned['record_id']]


def source_for(indices=(0, 1, 2)):
    value = snapshot(orders=[order(f'o{i}') for i in indices],
                     components=[{**component(f'c{i}'), 'order_id': f'o{i}'} for i in indices])
    value['source_datasets'] = {'source__orders': {'status': 'connected',
        'rows': [{'id': 'display0', 'order_no': 'display0'}], 'total': 1,
        'source_version': 'synthetic', 'as_of': value['as_of'], 'source_tables': ['orders'], 'missing_tables': []}}
    return value


def prepare(client, source, batch_id, bindings):
    result = calculate(source)
    batch = SimpleNamespace(id=batch_id, source_manifest={'fingerprint': 'synthetic-source'}, result_hash='synthetic-result')
    def bind(value):
        # Exercise the same catalog validator used by the HTTP catalog API.
        # Shared navigation tables are distinct exact views with real parts.
        get_catalog(value)
        bindings.append(value)
    adapter = UnifiedFinanceFeishuAdapter(None, binding_callback=bind)
    plan = adapter._plan(client, source, result, batch)
    adapter._plans[batch_id] = plan
    return adapter, result, batch, plan


def execute(client, adapter, source, result, batch, plan):
    client.install_fake_formula_results(plan)
    client.remote.archived_batches.add(batch.id)
    receipt = adapter.execute(snapshot=source, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert receipt['state'] == 'passed' and receipt['difference_count'] == 0
    adapter.finalize_verified_navigation({'batch_id':batch.id,'state':'verified_preview',
        'external_contract':plan['contract'],'verification':receipt})
    return receipt


def test_prefetched_write_observation_is_not_reused_for_final_validation():
    client=MemoryRollingFeishu();source=source_for();bindings=[]
    adapter,result,batch,plan=prepare(client,source,1,bindings)
    client.read_concurrency=3
    def read_many(keys,read):
        for key in keys:yield key,read(client,key)
    client.read_many=read_many
    client.install_fake_formula_results(plan);client.remote.archived_batches.add(batch.id)
    original=client.append_records;target='reports_monthly'
    def append(key,rows,**kwargs):
        response=original(key,rows,**kwargs)
        if key==list(plan['sealed'])[-1]:
            table=client.remote.tables[client.state['tables'][target]['table_id']]
            next(iter(table['records'].values()))['fields']['利润']=123456
        return response
    client.append_records=append
    with pytest.raises(ValueError,match='external_amount_readback_mismatch'):
        adapter.execute(snapshot=source,result=result,batch=batch,state={},checkpoint=lambda _:None)
    assert not bindings


def forced_partitions(monkeypatch, budgets):
    original = adapter_module.plan_table
    def lowered(client, spec, rows, **kwargs):
        return original(client, spec, rows, row_limit=budgets.get(spec['key'], 18000))
    monkeypatch.setattr(adapter_module, 'plan_table', lowered)


def test_complete_rolling_plan_execute_restart_result_expansion_formula_generation_and_notes(monkeypatch):
    budgets = {'calculation_01': 2, 'expenses': 2}; forced_partitions(monkeypatch, budgets)
    client = MemoryRollingFeishu(); bindings = []; source = source_for()
    adapter, result, batch, first = prepare(client, source, 1, bindings)
    assert len(parts_for(client.state, 'calculation_01')) == 2
    assert 'partition_directory' in first['sealed']
    first_generation = first['calc'].topology.generation
    original_formula_columns = {k: deepcopy(t['fields']) for k, t in client.remote.tables.items()}
    first_routes = routing(client, 'calculation_01')
    expense = first['sealed']['expenses'][0]; expense_id = stable_identity(expense)
    execute(client, adapter, source, result, batch, first)
    note_physical, noted = client.find_record('expenses', expense_id)
    noted['fields']['你的备注'] = '人工核对保留'
    note_record_id = noted['record_id']; original_note_row = deepcopy(noted)
    client.state['published_batches'] = [1]
    assert all(k in bindings[-1] for k in first['inputs'])
    assert bindings[-1]['calculation_01']['partition_navigation']
    assert len(bindings[-1]['calculation_01']['parts']) == 2

    # A process restart and pure readable-result partition cannot create a
    # different formula generation or move previous source identities.
    client = MemoryRollingFeishu(deepcopy(client.state), client.remote)
    budgets['orders__orders'] = 2
    source = deepcopy(source)
    source['source_datasets']['source__orders']['rows'].extend([
        {'id': f'display{i}', 'order_no': f'display{i}'} for i in (1, 2)])
    source['source_datasets']['source__orders']['total'] = 3
    adapter, result, batch, second = prepare(client, source, 2, bindings)
    assert second['calc'].topology.generation == first_generation
    assert routing(client, 'calculation_01') == first_routes
    assert len(parts_for(client.state, 'orders__orders')) == 2
    execute(client, adapter, source, result, batch, second)
    assert client.find_record('expenses', expense_id)[1]['fields']['你的备注'] == '人工核对保留'

    # Removing the noted item retains its exact physical record. New formula
    # inputs grow the topology and add new columns, leaving all old ones intact.
    client.state['published_batches'] = [1, 2]
    source = source_for((1, 2, 3, 4, 5))
    adapter, result, batch, third = prepare(client, source, 3, bindings)
    assert third['calc'].topology.generation != first_generation
    assert len(parts_for(client.state, 'calculation_01')) == 3
    for table_id, fields in original_formula_columns.items():
        for fid, column in fields.items():
            if column['type'] == 20: assert client.remote.tables[table_id]['fields'][fid] == column
    execute(client, adapter, source, result, batch, third)
    physical, retained = client.find_record('expenses', expense_id)
    assert physical == note_physical and retained['record_id'] == note_record_id
    assert retained['fields']['你的备注'] == original_note_row['fields']['你的备注']
    assert client.state['rolling'][physical]['rows'][expense_id]['retired']
    for logical, rows in {**third['inputs'], **third['sealed']}.items():
        observed = adapter._readback(client, logical, rows, batch.id)
        assert {row['记录编号'] for row in observed} == {row['记录编号'] for row in rows}
    assert set(adapter._plans[batch.id]) == {'calc','navigation_candidate'}
    assert not {'inputs','sealed','snapshot','result'} & set(adapter._plans[batch.id])


def test_complete_sharded_adapter_unknown_record_write_resumes_exact_rows(monkeypatch):
    forced_partitions(monkeypatch, {'calculation_01': 2})
    client = MemoryRollingFeishu(); bindings = []; source = source_for()
    adapter, result, batch, plan = prepare(client, source, 1, bindings)
    client.install_fake_formula_results(plan); client.remote.archived_batches.add(1)
    part = parts_for(client.state, 'calculation_01')[1]
    prefix = client.table_path(part)
    client.remote.accept_then_timeout = lambda method, path, payload: path == prefix+'/records/batch_create'
    with pytest.raises(TimeoutError):
        adapter.execute(snapshot=source, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert not bindings
    table = client.remote.tables[client.state['tables'][part]['table_id']]
    before = set(table['records'])
    receipt = execute(client, adapter, source, result, batch, plan)
    assert set(table['records']) == before and receipt['difference_count'] == 0


def test_complete_sharded_adapter_rejects_changed_current_generation_formula(monkeypatch):
    forced_partitions(monkeypatch, {'calculation_01': 2})
    client = MemoryRollingFeishu(); bindings = []; source = source_for()
    adapter, result, batch, plan = prepare(client, source, 1, bindings)
    client.install_fake_formula_results(plan)
    original = plan['calc'].verify
    def changed(*args, **kwargs):
        value = original(*args, **kwargs)
        identity = next(k for k in plan['calc'].formulas if '__part_002:' in k)
        physical, name = identity.split(':', 1)
        table = client.remote.tables[client.state['tables'][physical]['table_id']]
        column = next(v for v in table['fields'].values() if v['field_name'] == name)
        column['property']['formula_expression'] = '0'
        return value
    monkeypatch.setattr(plan['calc'], 'verify', changed)
    with pytest.raises(ValueError, match='formula_changed_during_calculation'):
        adapter.execute(snapshot=source, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert not bindings


def test_complete_sharded_adapter_wrong_formula_value_does_not_publish(monkeypatch):
    forced_partitions(monkeypatch, {'calculation_01': 2})
    client = MemoryRollingFeishu(); bindings = []; source = source_for()
    adapter, result, batch, plan = prepare(client, source, 1, bindings)
    client.install_fake_formula_results(plan)
    physical = parts_for(client.state, 'calculation_01')[1]
    table_id = client.state['tables'][physical]['table_id']
    identity = next(identity for (table, identity) in client.remote.formula_values if table == table_id)
    column = plan['calc'].actual_formula_name('calculation_01', '核算分')
    client.remote.formula_values[table_id, identity][column] += 1
    original = plan['calc'].verify
    monkeypatch.setattr(plan['calc'], 'verify', lambda *args, **kwargs: original(*args, **kwargs, attempts=1))
    receipt = adapter.execute(snapshot=source, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert receipt['state'] == 'failed' and receipt['difference_count'] > 0
    assert not bindings and adapter._plans[batch.id] is plan


def test_case_finalizer_uses_separate_navigation_and_does_not_change_sealed_finance(monkeypatch):
    forced_partitions(monkeypatch, {'calculation_01': 2, 'expenses': 2, 'control_06': 2})
    client = MemoryRollingFeishu(); bindings = []; source = source_for()
    adapter, result, batch, plan = prepare(client, source, 1, bindings)
    execute(client, adapter, source, result, batch, plan)
    navigation_id = client.state['tables']['partition_directory']['table_id']
    original_finance_navigation = deepcopy(client.remote.tables[navigation_id]['records'])
    original_contract = deepcopy(plan['contract'])
    cases = [{'id': f'case{i}', 'source_id': f'source{i}', 'last_checked_at': '2026-12-03T01:00:00',
              'status': 'needs_review', 'resolution': '待核', 'action': '核对原件',
              'retained_amount': {'reserve_cents': 100}} for i in range(3)]
    binding = adapter.finalize_cases({'batch_id': 1, 'state': 'financial_blocked'}, cases)
    assert binding['partition_navigation'] and binding['operational'] and binding['part_count'] == 2
    assert binding['table_id'] == client.state['tables']['case_partition_directory']['table_id']
    assert client.remote.tables[navigation_id]['records'] == original_finance_navigation
    assert plan['contract'] == original_contract
    assert digest(plan['sealed']) == plan['contract']['sealed_set_hash']
    nav_records = client.records('case_partition_directory')
    assert sum(r['fields']['记录数'] for r in nav_records) == len(cases)
    assert {r['fields']['来源编号'] for r in nav_records} == {'control_06'}
    status = adapter.finalize_status({'batch_id': 1, 'state': 'financial_blocked', 'cutoff': '2026-12-03'})
    assert status['table_id'] == client.state['tables']['control_04']['table_id']
