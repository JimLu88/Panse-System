"""One shared, readable navigation table for logical pages with overflow parts."""
from __future__ import annotations

import json
from copy import deepcopy

from app.services.unified_finance_directory import DIRECTORY_FIELDS, _link, display_plan
from app.services.unified_finance_sharding import parts_for


PARTITION_DIRECTORY = 'partition_directory'
CASE_DIRECTORY_KEY = 'case_partition_directory'
CASE_DIRECTORY_SPEC = {'key': CASE_DIRECTORY_KEY, 'name': '待核项目明细导航', 'base_key': 'finance_results',
                       'fields': DIRECTORY_FIELDS, 'previous_names': []}
NAVIGATION_STATE = 'partition_navigation_v1'
UNPUBLISHED_BATCH = '__未发布__'


def _filter_signature(conditions):
    try:
        return sorted((row.get('field_id'), row.get('operator'),
            json.dumps(json.loads(row.get('value', 'null')), sort_keys=True)) for row in conditions)
    except (TypeError, ValueError, AttributeError):
        return None


def _properties(logical, batch_id, fields, directory):
    conditions = [
        {'field_id': fields['来源编号']['field_id'], 'operator': 'is',
         'value': json.dumps([logical]), 'field_type': 1},
        {'field_id': fields['批次']['field_id'], 'operator': 'is',
         'value': json.dumps([str(batch_id)]), 'field_type': 1},
    ]
    visible = set(display_plan({'key': directory}, fields)['visible_fields'])
    props = {'filter_info': {'conjunction': 'and', 'conditions': conditions},
             'hidden_fields': [field['field_id'] for key, field in fields.items()
                               if key not in visible and not field.get('is_primary')]}
    return props


def _matches_properties(actual_properties, wanted):
    actual = actual_properties.get('filter_info', {})
    expected = wanted['filter_info']
    actual_hidden = actual_properties.get('hidden_fields')
    return (isinstance(actual, dict) and actual.get('conjunction') == 'and' and not actual.get('condition_omitted')
            and _filter_signature(actual.get('conditions', [])) == _filter_signature(expected['conditions'])
            and isinstance(actual_hidden, list) and all(isinstance(v, str) for v in actual_hidden)
            and sorted(actual_hidden) == sorted(wanted['hidden_fields']))


def _assert_properties(actual_properties, wanted, logical):
    actual = actual_properties.get('filter_info', {})
    if (not isinstance(actual, dict) or actual.get('conjunction') != 'and' or actual.get('condition_omitted')
            or _filter_signature(actual.get('conditions', [])) != _filter_signature(wanted['filter_info']['conditions'])):
        raise ValueError('partition_directory_filter_readback_failed:' + logical)
    if not _matches_properties(actual_properties, wanted):
        raise ValueError('partition_directory_visibility_readback_failed:' + logical)


def _read_properties(client, plan):
    view = client.request('GET', client.table_path(plan['directory']) + '/views/' + plan['view_id']).get('view')
    if not isinstance(view, dict):
        raise ValueError('partition_navigation_view_readback_invalid:' + plan['logical'])
    properties = view.get('property')
    # Feishu returns explicit null for a new, unconfigured grid. This is
    # empty metadata only; active and pending filters still require exact
    # readback below and must never be inferred from an empty response.
    if properties is None:
        return {}
    if not isinstance(properties, dict):
        raise ValueError('partition_navigation_view_property_invalid:' + plan['logical'])
    return properties


def _adopt_pending(client, entry, pending):
    target = pending['target']
    if target['batch_id'] is not None:
        entry['active'] = {key: target[key] for key in ('batch_id', 'slot', 'view_id', 'table_id', 'base_id')}
    entry['initialized'] = True
    entry.pop('pending', None)
    client.checkpoint(client.state)


def _recover_pending(client, entry):
    pending = entry.get('pending')
    if not pending:
        return
    actual = _read_properties(client, pending['target'])
    if not _matches_properties(actual, pending['after']):
        # Even an unchanged old filter does not establish that a timed-out
        # PATCH cannot still arrive. Keep it pending and never replay it.
        raise ValueError('partition_navigation_activation_unknown_readback_required:' + pending['target']['logical'])
    _adopt_pending(client, entry, pending)


def _write_properties_once(client, entry, plan, before):
    pending = {'target': deepcopy(plan), 'before': deepcopy(before), 'after': deepcopy(plan['property'])}
    entry['pending'] = pending
    client.checkpoint(client.state)
    failure = None
    try:
        client.request('PATCH', client.table_path(plan['directory']) + '/views/' + plan['view_id'],
                       json={'property': plan['property']})
    except Exception as exc:
        failure = exc
    try:
        actual = _read_properties(client, plan)
        _assert_properties(actual, plan['property'], plan['logical'])
    except Exception as exc:
        if failure is not None:
            raise ValueError('partition_navigation_activation_unknown_readback_required:' + plan['logical']) from failure
        raise exc
    _adopt_pending(client, entry, pending)


def _logical_view(client, logical, name, batch_id, fields, directory=PARTITION_DIRECTORY):
    """Prepare a bounded alternate slot without changing a verified view.

    Navigation has one stable view per logical page and at most two owned row
    identities per physical part. Candidate rows use the inactive slot. The
    caller activates only after its complete data/readback checks have passed.
    """
    view = client.named_view(directory, name + ' · 分表明细')
    table = client.state['tables'][directory]
    state_key = directory + ':' + logical
    entry = client.state.setdefault(NAVIGATION_STATE, {}).setdefault(state_key, {})
    _recover_pending(client, entry)
    identity = {'directory': directory, 'logical': logical, 'view_id': view['view_id'],
                'table_id': table['table_id'], 'base_id': table['app_token'], 'state_key': state_key}
    actual = _read_properties(client, identity)
    active = entry.get('active')
    if active:
        if any(active.get(k) != identity[k] for k in ('view_id', 'table_id', 'base_id')):
            raise ValueError('partition_navigation_active_identity_changed:' + logical)
        _assert_properties(actual, _properties(logical, active['batch_id'], fields, directory), logical)
    elif not entry.get('initialized') and not actual.get('filter_info'):
        # A brand-new view has no prior verified rows. Give it an explicit
        # empty filter; never expose all logical pages from the shared table.
        initial = {**identity, 'batch_id': None, 'slot': None,
                   'property': _properties(logical, UNPUBLISHED_BATCH, fields, directory)}
        _write_properties_once(client, entry, initial, actual)
    elif not entry.get('initialized'):
        # Upgrade an existing exact legacy view without replacing its old rows.
        candidates = [row for row in actual.get('filter_info', {}).get('conditions', [])
                      if row.get('field_id') == fields['批次']['field_id']]
        try:
            value = json.loads(candidates[0]['value'])
            previous = int(value[0])
            valid = len(candidates) == 1 and len(value) == 1 and previous > 0 and str(previous) == value[0]
        except (IndexError, KeyError, ValueError, TypeError):
            valid = False
        if not valid:
            raise ValueError('partition_navigation_legacy_filter_invalid:' + logical)
        _assert_properties(actual, _properties(logical, previous, fields, directory), logical)
        entry['active'] = active = {**{k: identity[k] for k in ('view_id', 'table_id', 'base_id')},
                                    'batch_id': previous, 'slot': 'legacy'}
        entry['initialized'] = True
        client.checkpoint(client.state)
    else:
        _assert_properties(actual, _properties(logical, UNPUBLISHED_BATCH, fields, directory), logical)
    active = entry.get('active')
    if active and active['batch_id'] == batch_id:
        if active['slot'] == 'legacy':
            raise ValueError('partition_navigation_legacy_requires_new_batch:' + logical)
        slot = active['slot']
    else:
        slot = 1 if active and active['slot'] == 0 else 0
    plan = {**identity, 'batch_id': batch_id, 'slot': slot,
            'property': _properties(logical, batch_id, fields, directory)}
    if entry.get('prepared') != plan:
        entry['prepared'] = deepcopy(plan)
        client.checkpoint(client.state)
    binding = {'base_id': table['app_token'], 'table_id': table['table_id'], 'verified': True,
        'partition_navigation': True,
        'feishu_url': f'https://my.feishu.cn/base/{table["app_token"]}?table={table["table_id"]}&view={view["view_id"]}'}
    if _link(binding) != binding['feishu_url']:
        raise ValueError('partition_directory_invalid_view_identity:' + logical)
    return binding


def _prepared(client, directory, logical, batch_id):
    plan = client.state.get(NAVIGATION_STATE, {}).get(directory + ':' + logical, {}).get('prepared')
    if not plan or plan.get('batch_id') != batch_id:
        raise ValueError('partition_navigation_not_prepared:' + logical)
    return deepcopy(plan)


def activate_partition_navigation(client, activation_plan):
    """Switch verified candidates, never claim multiple views change atomically.

    The caller must finish all candidate row readbacks before invoking this.
    Every PATCH has a durable pending record and an exact GET readback. A failed
    or unknown activation leaves the current readable slot and durable status;
    a later call only adopts its observed result, never blindly repeats PATCH.
    """
    if not isinstance(activation_plan, list):
        raise ValueError('invalid_partition_navigation_activation_plan')
    activated = []
    for plan in activation_plan:
        entry = client.state.get(NAVIGATION_STATE, {}).get(plan.get('state_key'), {})
        if entry.get('prepared') != plan:
            raise ValueError('partition_navigation_activation_plan_changed')
        _recover_pending(client, entry)
        actual = _read_properties(client, plan)
        active = entry.get('active')
        if active and all(active.get(k) == plan[k] for k in ('batch_id', 'slot', 'view_id', 'table_id', 'base_id')):
            _assert_properties(actual, plan['property'], plan['logical'])
        else:
            fields = client.fields(plan['directory'])
            before = _properties(plan['logical'], active['batch_id'] if active else UNPUBLISHED_BATCH,
                                 fields, plan['directory'])
            _assert_properties(actual, before, plan['logical'])
            _write_properties_once(client, entry, plan, actual)
        activated.append({'logical': plan['logical'], 'batch_id': plan['batch_id'], 'slot': plan['slot']})
    return {'state': 'verified', 'activated': activated, 'atomic_across_views': False}


def _ensure_navigation_schema(client, spec):
    client.ensure_tables(spec['base_key'], [spec])
    fields = client.fields(spec['key'])
    for column in DIRECTORY_FIELDS:
        existing = fields.get(column['field_name'])
        if existing and existing['type'] != column['type']:
            raise ValueError('partition_directory_field_type_changed:' + column['field_name'])
        if not existing:
            fields[column['field_name']] = client.ensure_field(spec['key'], column)
    return fields


def prepare_partition_navigation(client, catalog, parts, batch, counts):
    """Prepare metadata and sealed index rows, without writing business rows.

    parts is logical -> physical keys; counts contains each physical current
    row count. The caller includes sealed_tables in its ordinary archive,
    append and complete readback contract. No partition means no API action.
    """
    if not isinstance(parts, dict) or not isinstance(counts, dict):
        raise ValueError('invalid_partition_navigation_plan')
    batch_id = batch if type(batch) is int else getattr(batch, 'id', None)
    if type(batch_id) is not int or batch_id <= 0:
        raise ValueError('invalid_partition_navigation_batch')
    specs = {spec['table_key']: spec for spec in catalog['tables'] + catalog.get('support_tables', [])}
    split = {}
    names = set()
    for logical, values in parts.items():
        expected = parts_for({'table_partitions': parts}, logical)
        if values != parts_for(client.state, logical):
            raise ValueError('partition_navigation_route_changed:' + logical)
        # Case rows are generated only after the final freshness check. Their
        # navigation belongs to the independent operational case directory.
        if logical == 'control_06':
            continue
        if len(expected) == 1:
            continue
        if logical not in specs:
            raise ValueError('partition_navigation_unknown_logical_table:' + logical)
        name = specs[logical]['name']
        if name in names:
            raise ValueError('partition_navigation_duplicate_view_name:' + name)
        names.add(name)
        for physical in values:
            table = client.state.get('tables', {}).get(physical)
            if not table or not _link(table):
                raise ValueError('partition_navigation_table_missing:' + physical)
            if physical not in counts or type(counts[physical]) is not int or counts[physical] < 0:
                raise ValueError('partition_navigation_count_missing:' + physical)
        split[logical] = list(values)
    if not split:
        return {'bindings_override': {}, 'sealed_tables': {}, 'activation_plan': []}

    spec = {'key': PARTITION_DIRECTORY, 'name': '分表明细导航', 'base_key': 'finance_results',
            'fields': DIRECTORY_FIELDS, 'previous_names': []}
    fields = _ensure_navigation_schema(client, spec)
    primary = next((field['field_name'] for field in fields.values()
                    if field.get('is_primary') and field['type'] == 1), None)
    overrides, rows, activation_plan = {}, [], []
    for logical, physicals in sorted(split.items()):
        logical_spec = specs[logical]
        binding = _logical_view(client, logical, logical_spec['name'], batch_id, fields)
        plan = _prepared(client, PARTITION_DIRECTORY, logical, batch_id)
        activation_plan.append(plan)
        slot = plan['slot']
        binding.update(part_count=len(physicals), parts=list(physicals),
                       current_rows=sum(counts[part] for part in physicals))
        overrides[logical] = binding
        for position, physical in enumerate(physicals, 1):
            table = client.state['tables'][physical]
            current_binding = {**table, 'feishu_url': client.current_view_url(physical)}
            link = _link(current_binding)
            if not link or link != current_binding['feishu_url']:
                raise ValueError('partition_directory_part_view_invalid:' + physical)
            common = {'批次': str(batch_id), '来源编号': logical, '日期': '',
                '详情': json.dumps({'logical_table': logical, 'physical_table': physical,
                    'part_number': position, 'table_id': table['table_id']}, ensure_ascii=False, sort_keys=True)}
            row = {**common, '内容/订单': logical_spec['name'] + f' · 明细{position}', '分类': '当前明细',
                '表格链接': {'text': '打开明细', 'link': link}, '记录数': counts[physical],
                '处理结果': f'第{position}张，共{len(physicals)}张；合起来是本页面的全部当前明细。',
                '记录编号': f'{batch_id}:partition-directory:slot{slot}:{logical}:{physical}:current'}
            if primary:
                row.setdefault(primary, row['内容/订单'])
            rows.append(row)
            if logical_spec.get('allowed_note') and not logical_spec.get('read_only'):
                visible = set(display_plan(logical_spec, client.fields(physical))['visible_fields'])
                retained_url = client.retained_notes_view(physical, visible_fields=visible)
                if not retained_url or _link({**table, 'feishu_url': retained_url}) != retained_url:
                    raise ValueError('partition_directory_retained_view_invalid:' + physical)
                retained = {**common, '内容/订单': logical_spec['name'] + f' · 明细{position}的留存备注',
                    '分类': '留存备注', '表格链接': {'text': '查看留存备注', 'link': retained_url},
                    '处理结果': '原备注保留在原记录；也包括已退出当前版本的记录。',
                    '记录编号': f'{batch_id}:partition-directory:slot{slot}:{logical}:{physical}:notes'}
                if primary:
                    retained.setdefault(primary, retained['内容/订单'])
                rows.append(retained)
    return {'bindings_override': overrides, 'sealed_tables': {PARTITION_DIRECTORY: rows}, 'activation_plan': activation_plan}


def prepare_case_navigation(client, batch_id):
    """Stable operational link prepared before final case rows are available."""
    if type(batch_id) is not int or batch_id <= 0:
        raise ValueError('invalid_partition_navigation_batch')
    parts = parts_for(client.state, 'control_06')
    for physical in parts:
        table = client.state.get('tables', {}).get(physical)
        if not table or not _link(table):
            raise ValueError('partition_navigation_table_missing:' + physical)
    fields = _ensure_navigation_schema(client, CASE_DIRECTORY_SPEC)
    binding = _logical_view(client, 'control_06', '待核项目', batch_id, fields, CASE_DIRECTORY_KEY)
    binding.update(operational=True, part_count=len(parts))
    return binding


def case_activation_plan(client, batch_id):
    """Activation token for the independently verified operational case rows."""
    return [_prepared(client, CASE_DIRECTORY_KEY, 'control_06', batch_id)]


def case_navigation_rows(client, batch_id, parts, counts):
    """Only control_06 navigation; caller separately writes/readbacks these rows.

    This operational table never alters the shared sealed financial navigation.
    parts is the ordered physical-key list for control_06; counts is per-part.
    """
    if type(batch_id) is not int or batch_id <= 0:
        raise ValueError('invalid_partition_navigation_batch')
    if not isinstance(counts, dict):
        raise ValueError('invalid_partition_navigation_plan')
    if parts != parts_for(client.state, 'control_06'):
        raise ValueError('partition_navigation_route_changed:control_06')
    if CASE_DIRECTORY_KEY not in client.state.get('tables', {}):
        raise ValueError('case_partition_navigation_not_prepared')
    slot = _prepared(client, CASE_DIRECTORY_KEY, 'control_06', batch_id)['slot']
    fields = client.fields(CASE_DIRECTORY_KEY)
    primary = next((field['field_name'] for field in fields.values()
                    if field.get('is_primary') and field['type'] == 1), None)
    rows = []
    for position, physical in enumerate(parts, 1):
        if physical not in counts or type(counts[physical]) is not int or counts[physical] < 0:
            raise ValueError('partition_navigation_count_missing:' + physical)
        table = client.state.get('tables', {}).get(physical)
        if not table or not _link(table):
            raise ValueError('partition_navigation_table_missing:' + physical)
        current = {**table, 'feishu_url': client.current_view_url(physical)}
        link = _link(current)
        if not link or link != current['feishu_url']:
            raise ValueError('partition_directory_part_view_invalid:' + physical)
        row = {'内容/订单': f'待核项目 · 明细{position}', '分类': '当前待核项目',
            '表格链接': {'text': '打开明细', 'link': link}, '记录数': counts[physical],
            '处理结果': f'第{position}张，共{len(parts)}张；处理状态以这次运行的实际回执为准。',
            '日期': '', '批次': str(batch_id), '来源编号': 'control_06',
            '记录编号': f'{batch_id}:case-partition-directory:slot{slot}:control_06:{physical}',
            '详情': json.dumps({'logical_table': 'control_06', 'physical_table': physical,
                'part_number': position, 'operational': True}, ensure_ascii=False, sort_keys=True)}
        if primary:
            row.setdefault(primary, row['内容/订单'])
        rows.append(row)
    return rows
