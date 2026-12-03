"""Stable overflow partitions for the current Feishu review workspace.

Existing identities never move, even when retired or currently without a note.
Routing reservations use the existing per-table durable ownership checkpoint.
The 18k planning budget leaves headroom under the observed 20k record limit.
"""
from __future__ import annotations

from contextlib import closing
from app.services.unified_finance_feishu import scalar, read_many
from app.services.unified_finance_rolling import RollingShadowFeishu, stable_identity

SOFT_ROW_LIMIT = 18_000
HARD_ROW_LIMIT = 20_000


def parts_for(state, logical):
    parts = state.get('table_partitions', {}).get(logical, [logical])
    if (not isinstance(parts, list) or not parts or parts[0] != logical
            or len(parts) != len(set(parts))
            or any(part != (logical if i == 0 else f'{logical}__part_{i+1:03d}')
                   for i, part in enumerate(parts))):
        raise ValueError('invalid_table_partition_identity:' + logical)
    return list(parts)


def read_union(client, logical, *, notes_only=False):
    """Read all physical parts without changing the client's physical API."""
    read = client.notes_records if notes_only else client.records
    seen = set()
    for physical in parts_for(client.state, logical):
        for record in read(physical):
            identity = scalar(record.get('fields', {}).get('记录编号'))
            if identity:
                if identity in seen:
                    raise ValueError('duplicate_partition_record_identity:' + logical)
                seen.add(identity)
            yield {**record, '_physical_table': physical}


def routing(client, logical):
    routes = {}
    for part in parts_for(client.state, logical):
        owned = client.state.get('rolling', {}).get(part, {})
        reservations = owned.get('route_reservations', [])
        if (not isinstance(reservations, list) or len(reservations) != len(set(reservations))
                or any(not isinstance(value, str) or not value for value in reservations)):
            raise ValueError('invalid_partition_route_reservations:' + logical)
        identities = set(owned.get('rows', {})) | set(reservations)
        identities.update(item['logical_id'] for item in (owned.get('pending') or {}).get('items', []))
        for identity in identities:
            if identity in routes and routes[identity] != part:
                raise ValueError('partition_identity_owned_twice:' + logical)
            routes[identity] = part
    return routes


def _count(client, key):
    response = client.request('GET', client.table_path(key) + '/records', params={'page_size': 1})
    value = response.get('total')
    if value is None:
        return len(client.records(key))
    if type(value) is not int or value < 0:
        raise ValueError('partition_record_count_invalid:' + key)
    return value


def _schema(client, spec):
    current = client.fields(spec['key'])
    for column in spec['fields']:
        found = current.get(column['field_name'])
        if found and found['type'] != column['type']:
            raise ValueError('owned_field_type_changed:' + spec['key'] + ':' + column['field_name'])
        if not found:
            client.ensure_field(spec['key'], column)


def plan_table(client, spec, rows, *, row_limit=SOFT_ROW_LIMIT):
    """Durably reserve routes before any business record write.

    The normal table creator owns unknown-create recovery and the Base table
    budget. A failed attempt never reallocates an identity to another table.
    """
    if not isinstance(client, RollingShadowFeishu):
        return [spec['key']]
    if type(row_limit) is not int or not 1 <= row_limit <= SOFT_ROW_LIMIT:
        raise ValueError('invalid_partition_row_budget')
    logical = spec['key']
    desired = [stable_identity(row) for row in rows]
    if len(set(desired)) != len(desired):
        raise ValueError('duplicate_rolling_identity')
    routes = routing(client, logical)
    missing = sorted(set(desired) - set(routes))
    parts = parts_for(client.state, logical)
    if len(parts) > 1:
        secondary = [{**spec, 'key': part, 'name': f'{spec["name"]} · 分表 {index+1}', 'previous_names': []}
                     for index, part in enumerate(parts) if index]
        client.ensure_tables(spec['base_key'], secondary)
        for value in secondary:
            _schema(client, value)
    if not missing:
        return parts
    used = {}
    for part in parts:
        owned = client._owned(part)
        pending = owned.get('pending') or {}
        pending_creates = {item['logical_id'] for item in pending.get('items', [])} if pending.get('kind') == 'create' else set()
        known = set(owned['rows'])
        # Unknown pending creates may or may not be remote yet. Count their
        # reservation conservatively; do not infer success or retry them here.
        observed = _count(client, part)
        if observed > HARD_ROW_LIMIT:
            raise ValueError('observed_partition_exceeds_record_limit:' + part)
        used[part] = (max(observed, len(known)) + len(pending_creates - known)
                      + len(set(owned.get('route_reservations', [])) - known - pending_creates))
    changed = set()
    for identity in missing:
        part = next((part for part in parts if used[part] < row_limit), None)
        if part is None:
            part = f'{logical}__part_{len(parts)+1:03d}'
            new_spec = {**spec, 'key': part, 'name': f'{spec["name"]} · 分表 {len(parts)+1}', 'previous_names': []}
            client.ensure_tables(spec['base_key'], [new_spec])
            _schema(client, new_spec)
            parts.append(part)
            client.state.setdefault('table_partitions', {})[logical] = list(parts)
            client.checkpoint(client.state)
            used[part] = _count(client, part)
            if used[part] >= row_limit:
                raise ValueError('new_partition_not_empty_or_full:' + part)
        client._owned(part).setdefault('route_reservations', []).append(identity)
        used[part] += 1
        changed.add(part)
    for part in sorted(changed):
        client._checkpoint(part)
    return parts


def split_rows(client, logical, rows):
    parts = parts_for(client.state, logical)
    if not isinstance(client, RollingShadowFeishu):
        return {logical: rows}
    routes = routing(client, logical)
    result = {part: [] for part in parts}
    seen = set()
    for row in rows:
        identity = stable_identity(row)
        if identity in seen:
            raise ValueError('duplicate_rolling_identity')
        seen.add(identity)
        physical = routes.get(identity)
        if physical is None:
            raise ValueError('partition_route_not_prepared:' + logical)
        result[physical].append(row)
    return result


def append_logical(client, logical, rows, *, observed_reader=None):
    if not isinstance(client, RollingShadowFeishu):
        return client.append_records(logical, rows)
    result = {}
    for physical, values in split_rows(client, logical, rows).items():
        options={} if observed_reader is None else {'observed_records':observed_reader(physical)}
        result.update(client.append_records(physical, values, **options))
        owned = client._owned(physical)
        remaining = [identity for identity in owned.get('route_reservations', []) if identity not in owned['rows']]
        if remaining != owned.get('route_reservations', []):
            owned['route_reservations'] = remaining
            client._checkpoint(physical)
    return result


def append_sets(client, datasets):
    """Prefetch at most three different tables; consume/write in original order.

    Observations live only for this pass. Full post-write verification remains
    the adapter's responsibility and must never reuse these observations.
    """
    if not isinstance(client,RollingShadowFeishu) or getattr(client,'read_concurrency',1)==1:
        for logical,rows in datasets.items():
            append_logical(client,logical,rows)
            yield logical
        return
    keys=[physical for logical in datasets for physical in parts_for(client.state,logical)]
    if len(keys)!=len(set(keys)):
        raise ValueError('duplicate_prefetch_physical_table')
    with closing(read_many(client,keys,lambda reader,key:reader.records(key))) as reads:
        def observed(physical):
            key,records=next(reads)
            if key!=physical:
                raise ValueError('prefetch_table_identity_mismatch')
            return records
        for logical,rows in datasets.items():
            append_logical(client,logical,rows,observed_reader=observed)
            yield logical
