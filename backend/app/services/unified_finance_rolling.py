"""Bounded current Feishu workspace backed by immutable local batch archives.

Each business identity keeps one remote record. Only this publisher's columns
may change; human notes and foreign fields survive. Prior values must match the
last readback, and uncertain writes are reconciled before any subsequent write.
Historical inputs/results live in the dedicated shadow archive and API.
"""
from __future__ import annotations

import copy
import gzip
import json
import os
from decimal import Decimal
from pathlib import Path

from app.services.unified_finance_feishu import ShadowFeishu, digest, scalar, validate_numeric_rows
from app.services.unified_finance_hash import archive_digest

WORKING_BATCH = 'current'
RETIRED_BATCH = 'retired'
OPERATIONAL_TABLES = {'control_04', 'control_06', 'partition_directory', 'case_partition_directory'}
HUMAN_EDITABLE_FIELDS = frozenset({'你的备注', '人工指定模式'})

# Count alone is insufficient for rows with many detail continuation columns.
# This is a conservative transport budget, not an asserted Feishu cell limit.
MAX_RECORD_PAYLOAD_BYTES = 256 * 1024


def record_chunks(items, encode_record):
    """Plan sequential requests within both row-count and UTF-8 body budgets.

    Plan the complete set before writing so an oversized individual record
    cannot be discovered only after earlier requests have changed the table.
    The envelope and commas match httpx's compact JSON encoding.
    """
    chunks = []; chunk = []; size = len(b'{"records":[]}')
    for item in items:
        encoded = json.dumps(encode_record(item), ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode('utf-8')
        if len(encoded) + len(b'{"records":[]}') > MAX_RECORD_PAYLOAD_BYTES:
            raise ValueError('finance_record_payload_budget_exceeded')
        addition = len(encoded) + bool(chunk)
        if chunk and (len(chunk) >= 500 or size + addition > MAX_RECORD_PAYLOAD_BYTES):
            chunks.append(chunk); chunk = []; size = len(b'{"records":[]}')
            addition = len(encoded)
        chunk.append(item); size += addition
    if chunk:
        chunks.append(chunk)
    return chunks


def archive_batch(root, batch_id, payload):
    root = Path(root) / 'archives'
    root.mkdir(parents=True, exist_ok=True)
    target = root / (str(int(batch_id)) + '.json.gz')
    value = {'schema': 'unified-finance-archive.v1', 'batch_id': int(batch_id), **payload}
    checksum = digest(value)
    if target.exists():
        if archive_digest(target) != checksum:
            raise ValueError('immutable_batch_archive_changed')
    else:
        temporary = target.with_suffix('.tmp')
        with gzip.open(temporary, 'wt', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
        os.replace(temporary, target)
    return {'path': str(target), 'sha256': checksum}


def archive_status_record(root, prior, record):
    """Preserve an operational status even when its financial prepare failed.

    Status rows are explicitly outside sealed finance archives. Never create
    a fictitious financial archive to permit their next status transition.
    """
    fields = {name: record['fields'].get(name) for name in prior['names']}
    if signature(fields, prior['names'], prior['numeric']) != prior['signature']:
        raise ValueError('status_history_controlled_value_changed')
    payload = {'schema': 'unified-finance-status-history.v1', 'table': 'control_04',
               'ownership': prior, 'fields': fields}
    checksum = digest(payload)
    directory = Path(root) / 'status-history'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (checksum + '.json')
    if path.exists():
        if digest(json.loads(path.read_text(encoding='utf-8'))) != checksum:
            raise ValueError('status_history_changed')
    else:
        temporary = path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != 'nt':
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return {'path': str(path), 'sha256': checksum}


def stable_identity(row, identity='记录编号'):
    ident = str(row[identity])
    prefix = str(row.get('批次')) + ':'
    if not row.get('批次') or not ident.startswith(prefix):
        raise ValueError('rolling_record_requires_batch_prefix')
    return ident[len(prefix):]


def matches(fields, expected):
    for name, value in expected.items():
        actual = scalar(fields.get(name))
        if actual in (None, '', []) and value in (None, '', []):
            continue
        if type(value) in (int, float):
            try:
                if actual is not None and Decimal(str(actual)) == Decimal(str(value)):
                    continue
            except Exception:
                pass
        elif actual == value:
            continue
        return False
    return True


def signature(fields, names, numeric):
    values = {}
    for name in names:
        value = scalar(fields.get(name))
        if value in (None, '', []):
            value = None
        elif name in numeric:
            try:
                value = str(Decimal(str(value)).normalize())
            except Exception:
                value = {'invalid': str(value)}
        values[name] = value
    return digest(values)


def ownership(record_id, fields, batch_id):
    managed = {k: v for k, v in fields.items() if k not in HUMAN_EDITABLE_FIELDS}
    names = sorted(managed)
    numeric = [n for n, v in managed.items() if type(v) in (int, float)]
    return {'record_id': record_id, 'names': names, 'numeric': numeric,
            'signature': signature(managed, names, numeric), 'batch_id': batch_id}


def changed_managed_fields(actual, after):
    """Compare with this invocation's fresh row, including explicit clears."""
    return {name:value for name,value in after.items()
            if (name not in HUMAN_EDITABLE_FIELDS or value not in (None, ''))
            and not matches(actual,{name:value})}


def retained_managed_fields(fields, prior):
    """Keep the original declared numeric types when a row is retired.

    Feishu list/get endpoints can serialize the same Number cell differently.
    Only the original numeric ownership metadata permits numeric conversion;
    text identities such as '001' must remain text.
    """
    after={name:scalar(fields.get(name)) for name in prior['names']}
    for name in prior['numeric']:
        value=after[name]
        if value in (None,'',[]):
            after[name]=None
            continue
        if isinstance(value,bool):raise ValueError('invalid_retained_numeric_value')
        number=Decimal(str(value))
        if not number.is_finite():raise ValueError('invalid_retained_numeric_value')
        after[name]=int(number) if number==number.to_integral_value() else float(number)
        if Decimal(str(after[name]))!=number:raise ValueError('retained_numeric_precision_loss')
    validate_numeric_rows([after])
    return after


class RollingShadowFeishu(ShadowFeishu):
    def __init__(self, db, state, checkpoint, *, archive_check, status_archive=None):
        super().__init__(db, state, checkpoint)
        self.archive_check = archive_check
        self.status_archive = status_archive
        self.working_set = bool(state.get('incremental_working_set_v1'))
        self.write_batch_id = None
        self.state.setdefault('rolling', {})
        self._fields_cache = {}

    def _owned(self, key):
        return self.state['rolling'].setdefault(key, {'rows': {}, 'pending': None})

    def uses_working_set(self, key):
        return self.working_set and key.split('__part_', 1)[0] not in OPERATIONAL_TABLES

    def record_batch_for(self, key, batch_id):
        return WORKING_BATCH if self.uses_working_set(key) else str(batch_id)

    def _archival_batch(self, key, row):
        if not self.uses_working_set(key):
            return row['批次']
        if type(self.write_batch_id) is not int or self.write_batch_id <= 0:
            raise ValueError('working_set_financial_batch_required')
        return str(self.write_batch_id)

    def _checkpoint(self, key):
        if getattr(self.checkpoint, 'supports_dirty_table', False):
            self.checkpoint(self.state, dirty_table=key)
        else:
            self.checkpoint(self.state)

    def _archive_previous(self, key, prior, record):
        if key == 'control_04' and self.status_archive is not None:
            self.status_archive(prior, record)
        else:
            self.archive_check(prior['batch_id'])

    def _adopt(self, key, pending, actual):
        owned = self._owned(key)
        for item in pending['items']:
            if item.get('retired'):
                prior=owned['rows'].get(item['logical_id'])
                if (not prior or item['record_id']!=prior['record_id']
                        or item['batch_id']!=prior['batch_id']
                        or set(item['after'])!=set(prior['names'])):
                    raise ValueError('retired_pending_ownership_changed')
                # Recover an earlier journal with number-as-text serialization
                # by exact original numeric type, without resending the write.
                item={**item,'after':retained_managed_fields(item['after'],prior)}
            if pending['kind']=='create':
                matches_=[r for r in actual.values() if scalar(r['fields'].get('记录编号'))==item['after']['记录编号']]
                if len(matches_)!=1:
                    raise ValueError('rolling_create_unknown_readback_required')
                record=matches_[0]
                item={**item,'record_id':record['record_id']}
            else:
                record = actual.get(item['record_id'])
            if pending['kind'] == 'delete':
                if record is not None:
                    raise ValueError('rolling_delete_unknown_readback_required')
                owned['rows'].pop(item['logical_id'], None)
            else:
                if record is None or not matches(record['fields'], item['after']):
                    raise ValueError('rolling_update_unknown_readback_required')
                owned['rows'][item['logical_id']] = ownership(item['record_id'], item['after'], item['batch_id'])
                # The physical current-set stamp is separate from the real,
                # immutable financial batch that last changed this record.
                if item['after'].get('批次') in (WORKING_BATCH, RETIRED_BATCH):
                    owned['rows'][item['logical_id']]['record_batch_id'] = item['after']['批次']
                if item.get('retired'):
                    owned['rows'][item['logical_id']]['retired'] = True
        owned['pending'] = None
        self._checkpoint(key)

    def append_records(self, key, rows, *, identity='记录编号', observed_records=None):
        # Interface-compatible with the immutable sample client. Normal jobs use
        # replacement only after preserving the previous full version locally.
        validate_numeric_rows(rows)
        owned = self._owned(key)
        remote = self.records(key) if observed_records is None else observed_records
        by_record = {r['record_id']: r for r in remote}
        if owned['pending']:
            if owned['pending'].get('retirement_recovery') and len(by_record)!=len(remote):
                raise ValueError('retirement_recovery_duplicate_readback')
            self._recover_rejected_retirement(key, owned['pending'], by_record)
            self._adopt(key, owned['pending'], by_record)
        # Earlier versions journaled creates by full batch identity only.
        # Do not let changing the batch prefix bypass such an unresolved write.
        for operation in self.state['operations'].values():
            if operation.get('state')=='unknown' and operation.get('table')==key:
                for ident in operation.get('identities',[]):
                    prefix,logical=str(ident).split(':',1)
                    prior=owned['rows'].get(logical)
                    record=by_record.get(prior.get('record_id')) if prior else None
                    if (not prior or str(prior.get('record_batch_id',prior['batch_id']))!=prefix or not record
                            or scalar(record['fields'].get(identity))!=ident
                            or signature(record['fields'],prior['names'],prior['numeric'])!=prior['signature']):
                        raise ValueError('rolling_legacy_create_unknown_requires_recovery')
                operation['state']='reconciled'
                self._checkpoint(key)
        desired = {}
        for row in rows:
            if self.uses_working_set(key) and str(row.get('批次')) != WORKING_BATCH:
                raise ValueError('working_set_row_stamp_required')
            logical = stable_identity(row, identity)
            if logical in desired:
                raise ValueError('duplicate_rolling_identity')
            desired[logical] = {n: v for n, v in row.items() if n not in HUMAN_EDITABLE_FIELDS}
        update = []
        missing = []
        ids = {}
        for logical, row in desired.items():
            prior = owned['rows'].get(logical)
            if prior is None:
                missing.append(row)
                continue
            record = by_record.get(prior['record_id'])
            if record is None:
                raise ValueError('owned_rolling_record_missing')
            if signature(record['fields'], prior['names'], prior['numeric']) != prior['signature']:
                raise ValueError('rolling_controlled_value_changed:' + key + ':' + logical)
            # Missing numeric/text values are explicitly cleared, never left
            # behind as yesterday's known amount after a source becomes unknown.
            after = {**{name: None for name in prior['names'] if name not in HUMAN_EDITABLE_FIELDS}, **row}
            ids[row[identity]] = record['record_id']
            if matches(record['fields'], after):
                continue
            self._archive_previous(key, prior, record)
            update.append({'logical_id': logical, 'record_id': record['record_id'],
                           'after': after, 'batch_id': self._archival_batch(key, row)})
        if self.uses_working_set(key):
            # Retired rows keep their record ID and human notes. An explicit
            # non-current stamp excludes them from both formulas and views.
            for logical, prior in owned['rows'].items():
                if logical in desired:
                    continue
                record = by_record.get(prior['record_id'])
                if record is None or signature(record['fields'],prior['names'],prior['numeric']) != prior['signature']:
                    raise ValueError('retired_rolling_record_changed')
                if prior.get('retired') and prior.get('record_batch_id') == RETIRED_BATCH:
                    continue
                self._archive_previous(key, prior, record)
                after = retained_managed_fields(record['fields'],prior)
                after.update({'批次':RETIRED_BATCH,identity:RETIRED_BATCH+':'+logical})
                update.append({'logical_id':logical,'record_id':prior['record_id'], 'after':after,
                    # The retiring snapshot no longer contains this source.
                    # Notes must still resolve against its last real version.
                    'batch_id':prior['batch_id'],'retired':True})
        # Check before changing any row: do not partly update a table and then
        # discover that new identities cannot fit. Overflow planning happens
        # at the logical-table layer and never moves existing human notes.
        from app.services.unified_finance_sharding import HARD_ROW_LIMIT
        if len(remote) + len(missing) > HARD_ROW_LIMIT:
            raise ValueError('partition_record_capacity_exceeded:' + key)
        def encode_update(r):
            return {'record_id': r['record_id'],
                    'fields': changed_managed_fields(by_record[r['record_id']]['fields'], r['after'])}
        update_chunks = record_chunks(update, encode_update)
        create_chunks = record_chunks(missing, lambda row: {'fields': row})
        for chunk in update_chunks:
            pending = {'kind': 'update', 'items': copy.deepcopy(chunk)}
            owned['pending'] = pending
            self._checkpoint(key)
            patches=[{'record_id': r['record_id'],
                'fields':changed_managed_fields(by_record[r['record_id']]['fields'],r['after'])}
                for r in chunk]
            try:
                response=self.request('POST', self.table_path(key) + '/records/batch_update',
                    json={'records': patches})
            except Exception as exc:
                # Only this observed rejection of two retirement labels gets
                # one future, fresh-read recovery. Financial writes, creates,
                # timeouts and unclassified outcomes retain the existing gate.
                if (getattr(exc,'code',None)==1254002 and all(r.get('retired') for r in chunk)
                        and all(set(p['fields'])=={'批次','记录编号'}
                            and p['fields']['批次']==RETIRED_BATCH for p in patches)):
                    pending['retirement_recovery']={'code':1254002,'attempts':0,'patch_hash':digest(patches)}
                    self._checkpoint(key)
                raise
            returned=response.get('records') or []
            current={r['record_id']:r for r in returned}
            if len(current)!=len(chunk) or len(returned)!=len(chunk) or set(current)!={r['record_id'] for r in chunk}:
                raise ValueError('rolling_update_incomplete_response')
            # Some API versions may return only patched fields. Never merge
            # them with the old read and pretend that is a fresh full receipt.
            # A complete response adopts directly; a partial one must first
            # fetch the real complete rows. Pending.after stays complete.
            if any(any(name not in current[item['record_id']].get('fields',{}) and value not in (None,'',[])
                       for name,value in item['after'].items()) for item in chunk):
                current={r['record_id']:r for r in self.records_by_ids(key,[item['record_id'] for item in chunk])}
            # Verify every returned field here. The adapter independently
            # rereads the complete table at the end. An unknown request is
            # reconciled from one fresh full read on the next invocation.
            self._adopt(key, pending, current)
        for chunk in create_chunks:
            pending={'kind':'create','items':[{'logical_id':stable_identity(row,identity),
                'after':copy.deepcopy(row),'batch_id':self._archival_batch(key,row)} for row in chunk]}
            owned['pending']=pending;self._checkpoint(key)
            response=self.request('POST',self.table_path(key)+'/records/batch_create',
                json={'records':[{'fields':row} for row in chunk]})
            created=response.get('records') or []
            self._adopt(key,pending,{r['record_id']:r for r in created})
            for row in chunk:
                ids[row[identity]]=owned['rows'][stable_identity(row,identity)]['record_id']
        if self.uses_working_set(key):
            return ids
        retired = False
        for logical, prior in list(owned['rows'].items()):
            if logical in desired:
                continue
            record = by_record.get(prior['record_id'])
            if record is None or signature(record['fields'], prior['names'], prior['numeric']) != prior['signature']:
                raise ValueError('retired_rolling_record_changed')
            self._archive_previous(key, prior, record)
            # There is no conditional delete API: a person could add a note
            # after this read. Retain retired identities in their original
            # batch, even when the note currently looks empty. Current views
            # exclude them; the retained-note view and archive preserve them.
            if not prior.get('retired'):
                prior['retired']=True;retired=True
        if retired:
            self._checkpoint(key)
        return ids

    def _recover_rejected_retirement(self,key,pending,actual):
        marker=pending.get('retirement_recovery')
        if not marker:return
        items=pending.get('items',[])
        if all(r.get('record_id') in actual and matches(actual[r['record_id']]['fields'],r['after']) for r in items):
            return  # The first request succeeded; adopt, never resend.
        if (marker.get('code')!=1254002 or marker.get('attempts')!=0
                or pending.get('kind')!='update' or not items or len(items)>500
                or len({r.get('record_id') for r in items})!=len(items)):
            raise ValueError('retirement_recovery_requires_review')
        patches=[];owned=self._owned(key)
        for item in items:
            prior=owned['rows'].get(item.get('logical_id'));record=actual.get(item.get('record_id'))
            if (not item.get('retired') or not prior or not record
                    or item['record_id']!=prior['record_id'] or item['batch_id']!=prior['batch_id']
                    or set(item['after'])!=set(prior['names'])
                    or signature(record['fields'],prior['names'],prior['numeric'])!=prior['signature']):
                raise ValueError('retirement_recovery_original_changed')
            patch=changed_managed_fields(record['fields'],item['after'])
            if patch!={'批次':RETIRED_BATCH,'记录编号':RETIRED_BATCH+':'+item['logical_id']}:
                raise ValueError('retirement_recovery_not_labels_only')
            self._archive_previous(key,prior,record)
            patches.append({'record_id':item['record_id'],'fields':patch})
        if digest(patches)!=marker['patch_hash']:
            raise ValueError('retirement_recovery_patch_changed')
        marker['attempts']=1
        self._checkpoint(key)  # Durable bound before any external write.
        self.request('POST',self.table_path(key)+'/records/batch_update',json={'records':patches})
        fresh=self.records_by_ids(key,[r['record_id'] for r in items])
        if len(fresh)!=len(items) or {r['record_id'] for r in fresh}!={r['record_id'] for r in items}:
            raise ValueError('retirement_recovery_incomplete_readback')
        actual.update({r['record_id']:r for r in fresh})

    def named_view(self,key,name):
        views = self.page_all(self.table_path(key)+'/views')
        matches_ = [v for v in views if v['view_name'] == name]
        if len(matches_) > 1:
            raise ValueError('duplicate_named_view')
        view_key=key+':'+name
        owned=self.state.setdefault('current_views',{})
        if matches_:
            view=matches_[0]
            if owned.get(view_key,{}).get('view_id') not in (None,view['view_id']):
                raise ValueError('owned_view_identity_changed')
        else:
            if view_key in owned:
                raise ValueError('view_create_unknown_or_owned_missing')
            owned[view_key]={'state':'claimed'};self.checkpoint(self.state)
            view=self.request('POST',self.table_path(key)+'/views',json={'view_name':name,'view_type':'grid'})['view']
        confirmed={'state':'created','view_id':view['view_id']}
        if owned.get(view_key)!=confirmed:
            owned[view_key]=confirmed
            self.checkpoint(self.state)
        return view

    def current_view_url(self,key):
        view=self.named_view(key,'当前核对')
        t=self.state['tables'][key]
        return f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}&view={view["view_id"]}'

    def fixed_view(self, key, batch_id, *, visible_fields=None,year=None,view_name='当前核对',field_metadata=None):
        """One current view per table; immutable historical batches stay in ERP."""
        fields = self.fields(key) if field_metadata is None else field_metadata
        view=self.named_view(key,view_name)
        expected=[{
            'field_id': fields['批次']['field_id'], 'operator': 'is',
            'value': json.dumps([str(batch_id)]), 'field_type': 1}]
        if year is not None:
            if type(year) is not int or not 2000<=year<=9999 or '月份' not in fields:
                raise ValueError('invalid_monthly_view_year')
            expected.append({'field_id':fields['月份']['field_id'],'operator':'contains',
                             'value':json.dumps([str(year)+'-']),'field_type':1})
        props = {'filter_info': {'conjunction': 'and', 'conditions': expected}}
        if visible_fields:
            props['hidden_fields'] = [f['field_id'] for n, f in fields.items()
                                      if n not in visible_fields and not f.get('is_primary')]
        path = self.table_path(key)+'/views/'+view['view_id']
        def normalized(values):
            try:
                return sorted((c.get('field_id'),c.get('operator'),json.dumps(json.loads(c.get('value','null')),sort_keys=True)) for c in values)
            except (AttributeError,TypeError,ValueError):
                return None
        def filter_matches(properties):
            saved=properties.get('filter_info') or {}
            return (saved.get('conjunction')=='and' and not saved.get('condition_omitted')
                    and normalized(saved.get('conditions',[]))==normalized(expected))
        def visibility_matches(properties):
            return ('hidden_fields' not in props or
                    sorted(properties.get('hidden_fields') or [])==sorted(props['hidden_fields']))
        # A fresh read proves an unchanged view already satisfies this version.
        # Do not PATCH hundreds of identical views on every incremental run.
        saved=self.request('GET',path)['view'].get('property') or {}
        if not (filter_matches(saved) and visibility_matches(saved)):
            self.request('PATCH', path, json={'property': props})
            saved=self.request('GET',path)['view'].get('property') or {}
        if not filter_matches(saved):
            raise ValueError('current_view_filter_readback_failed')
        if not visibility_matches(saved):
            raise ValueError('current_view_visibility_readback_failed')
        t = self.state['tables'][key]
        return f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}&view={view["view_id"]}'

    def retained_notes_view(self,key,*,visible_fields,field_metadata=None):
        """A separate discoverable view for notes on rows no longer current."""
        fields=self.fields(key) if field_metadata is None else field_metadata
        if '你的备注' not in fields:
            return None
        view=self.named_view(key,'全部留存备注')
        path=self.table_path(key)+'/views/'+view['view_id']
        props={'filter_info':{'conjunction':'and','conditions':[{
            'field_id':fields['你的备注']['field_id'],'operator':'isNotEmpty','field_type':1}]},
            'hidden_fields':[f['field_id'] for n,f in fields.items() if n not in set(visible_fields)|{'批次','你的备注'} and not f.get('is_primary')]}
        self.request('PATCH',path,json={'property':props})
        saved=self.request('GET',path)['view'].get('property',{}).get('filter_info',{})
        conditions=saved.get('conditions',[])
        if (saved.get('conjunction')!='and' or saved.get('condition_omitted') or len(conditions)!=1
                or conditions[0].get('field_id')!=fields['你的备注']['field_id'] or conditions[0].get('operator')!='isNotEmpty'):
            raise ValueError('retained_note_view_readback_failed')
        t=self.state['tables'][key]
        return f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}&view={view["view_id"]}'
