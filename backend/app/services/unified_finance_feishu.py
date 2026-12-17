"""Dedicated Feishu shadow workspace; never use destructive generic sync.

All writes are sequential. Caller holds the workspace lock and supplies a
durable checkpoint callback. Unknown creates are read back, never blindly
replayed. Manual notes and foreign fields are never overwritten/deleted.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal

import httpx

from app.services import feishu_client as fc

def digest(value):
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest(value)


def read_many(client,keys,read):
    """Adapters without parallel transport keep their existing serial contract."""
    if callable(getattr(client,'read_many',None)):
        yield from client.read_many(keys,read)
    else:
        for key in keys:yield key,read(client,key)

BASE_NAMES = {
    'calculation':'畔色财务 · 统一计算（并行核对）',
    'finance':'畔色财务 · 页面核对（并行）',
    'source':'畔色财务 · 来源页面（并行）',
    'tools':'畔色财务 · 工具状态（并行）',
}
BASE_ALIASES={'统一财务计算中心':'calculation','核心财务结果':'finance','来源业务结果':'source','非财务工具结果':'tools'}
BASE_ALIASES.update({'finance_calculation':'calculation','finance_results':'finance','source_results':'source','business_sources':'source','tools_status':'tools'})
# Live Feishu input test rounded 9007199254740989 to 9007199254740980.
# Its stored Number fields preserve 15 significant decimal digits, stricter
# than Python/JS's 53-bit integer range. Validate before any external write.
MAX_EXACT_INT=999_999_999_999_999


def scalar(value):
    # Feishu may decorate a URL cell with type=url on update/readback.
    # Keep both the destination and label exact; only this observed transport
    # discriminator is metadata. Unknown keys/types must still fail comparison.
    if (isinstance(value,dict) and value.get('type')=='url'
            and set(value)<= {'link','text','type'}
            and isinstance(value.get('link'),str)
            and isinstance(value.get('text'),str)):
        return {key:item for key,item in value.items() if key!='type'}
    if isinstance(value,list) and all(isinstance(v,dict) and 'text' in v for v in value):
        return ''.join(v['text'] for v in value)
    return value


def number(value):
    if isinstance(value,bool) or value is None:
        raise ValueError('missing_or_boolean_formula_result')
    result=Decimal(str(scalar(value)))
    if not result.is_finite() or result!=result.to_integral_value() or abs(result)>MAX_EXACT_INT:
        raise ValueError('formula_result_not_exact_integer')
    return int(result)


def validate_numeric_rows(rows):
    for row in rows:
        for value in row.values():
            if type(value) not in (int,float):
                continue
            numeric=Decimal(str(value))
            if not numeric.is_finite() or abs(numeric)>MAX_EXACT_INT or len(numeric.normalize().as_tuple().digits)>15:
                raise ValueError('feishu_numeric_precision_limit')


def field(name, type_=1, **properties):
    value={'field_name':name,'type':type_}
    if properties:
        value['property']=properties
    return value


def rounding_expression(numerator,denominator):
    # Never add .5 to a large integer: IEEE-754 can lose it before INT.
    # Subtract the exact remainder before division, then compare to ceil(d/2).
    n=f'ABS({numerator})'; d=f'({denominator})'; r=f'MOD({n},{d})'
    value=f'(({n}-{r})/{d}+IF({r}>=INT({d}/2)+MOD({d},2),1,0))'
    return f'IF({numerator}>=0,{value},-{value})'


class ShadowFeishu:
    def __init__(self,db,state,checkpoint):
        self.db=db;self.state=state;self.checkpoint=checkpoint
        self.state.setdefault('bases',{});self.state.setdefault('tables',{});self.state.setdefault('operations',{})
        self._http_client=None;self._closed=False
        self.read_concurrency=1
        self.input_columns={}

    def request_headers(self):
        return fc._headers(self.db)

    def refresh_read_credentials(self):
        # Called only by the owner thread, never as a reason to replay a write.
        fc.get_tenant_access_token(self.db,force=True)
        return True

    def read_many(self,keys,read):
        """One fresh read barrier, bounded to three independent GET clients.

        Credentials are obtained on the owner thread. SQLAlchemy sessions,
        writes and checkpoints are never used by the reader threads. Results
        are consumed in source order; at most three tables are prefetched.
        Nothing is cached across barriers or formula convergence attempts.
        """
        workers=self.read_concurrency
        if type(workers) is not int or not 1<=workers<=3:
            raise ValueError('invalid_finance_read_concurrency')
        if workers==1:
            for key in keys:yield key,read(self,key)
            return
        if self._closed:raise RuntimeError('shadow_feishu_client_closed')
        headers=self.request_headers()
        credential_generation=0
        state={name:self.state.get(name,{}) for name in ('bases','tables','table_partitions')}
        def no_checkpoint(*args,**kwargs):raise ValueError('read_barrier_cannot_checkpoint')
        class Reader(ShadowFeishu):
            def request_headers(self):return headers
            def refresh_read_credentials(self):return False
            def request(self,method,path,**kwargs):
                if method.upper()!='GET':raise ValueError('read_barrier_get_only')
                return super().request(method,path,**kwargs)
        iterator=iter(keys)
        with ExitStack() as cleanup:
            readers=[cleanup.enter_context(Reader(None,dict(state),no_checkpoint)) for _ in range(workers)]
            for reader in readers:
                reader.input_columns=self.input_columns
            # The executor exits before the clients, including on an error or
            # early generator close. In-flight GETs cannot outlive this barrier.
            with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='finance-read') as pool:
                pending=deque()
                for reader in readers:
                    try:key=next(iterator)
                    except StopIteration:break
                    pending.append((key,reader,credential_generation,pool.submit(read,reader,key)))
                while pending:
                    key,reader,generation,future=pending.popleft()
                    try:
                        value=future.result()
                    except fc.FeishuError as exc:
                        if exc.code!=99991663:raise
                        # The observed invalid-token response can arrive after
                        # a long barrier. Refresh on the session-owning thread;
                        # queued readers from the old generation share it.
                        if generation==credential_generation:
                            self.refresh_read_credentials()
                            headers=self.request_headers()
                            credential_generation+=1
                        # One fresh GET-only replay of this read. A second
                        # failure propagates; no checkpoint or write is retried.
                        value=pool.submit(read,reader,key).result()
                    yield key,value
                    try:following=next(iterator)
                    except StopIteration:continue
                    pending.append((following,reader,credential_generation,pool.submit(read,reader,following)))

    def request(self,method,path,**kwargs):
        if self._closed:
            raise RuntimeError('shadow_feishu_client_closed')
        if self._http_client is None:
            # Isolated from the shared ERP client used by other workflows.
            self._http_client=httpx.Client(
                timeout=httpx.Timeout(45.0,connect=10.0,read=45.0,write=45.0,pool=10.0),
                limits=httpx.Limits(max_connections=2,max_keepalive_connections=2,keepalive_expiry=60.0),
                follow_redirects=False)
        method=method.upper()
        # batch_get is a read despite its HTTP verb. Only the exact documented
        # record lookup endpoint is replayable; batch_update/create stay unknown.
        read_only = method == 'GET' or (method == 'POST' and re.fullmatch(
            r'/bitable/v1/apps/[A-Za-z0-9_-]+/tables/[A-Za-z0-9_-]+/records/batch_get', path) is not None)
        # Reduce the response size only for a record listing with a stable
        # cursor and full duplicate/total checks. Never replay a write.
        listing=(method=="GET" and re.fullmatch(
            r"/bitable/v1/apps/[A-Za-z0-9_-]+/tables/[A-Za-z0-9_-]+/records",path)
            and isinstance(kwargs.get("params"),dict)
            and type(kwargs["params"].get("page_size")) is int)
        def smaller_page():
            if listing and kwargs["params"]["page_size"]>50:
                kwargs["params"]={**kwargs["params"],"page_size":max(50,kwargs["params"]["page_size"]//2)}
        credentials_refreshed=False
        for attempt in range(4 if read_only else 1):
            try:
                response=self._http_client.request(method,fc._BASE+path,headers=self.request_headers(),**kwargs)
            except httpx.TransportError as exc:
                if listing and attempt<3:
                    smaller_page()
                    time.sleep(2**attempt)
                    continue
                if read_only and attempt==0:
                    continue
                # A write may already have happened. Its caller owns exact-ID
                # reconciliation; never replay a write at the transport layer.
                raise fc.FeishuError(f'飞书财务请求网络失败: {exc}') from exc
            # Observed GET 502/504 responses are gateway failures, often HTML.
            # Retry only reads within the existing shared four-request budget.
            # Writes remain unknown and must be reconciled by their caller.
            if read_only and response.status_code in (502, 503, 504):
                if attempt < 3:
                    time.sleep(2**attempt)
                    continue
                raise fc.FeishuError('飞书读取网关失败，已完成有界重试', code=response.status_code)
            if read_only and response.status_code == 429:
                if attempt < 3:
                    time.sleep(2**attempt)
                    continue
                raise fc.FeishuError('飞书读取限流，已完成有界重试', code=1254290)
            data=fc._json(response)
            if (read_only and data.get('code')==99991663 and attempt<3
                    and not credentials_refreshed and self.refresh_read_credentials()):
                credentials_refreshed=True
                continue
            # Feishu may acknowledge a write before its record index is ready.
            # Keep the same cursor and columns under the shared four-attempt budget.
            # A write error remains unknown to this layer and is never replayed.
            if read_only and data.get('code') in (fc.ERR_DATA_NOT_READY,1254290,1254291) and attempt<3:
                if data.get("code") in (fc.ERR_DATA_NOT_READY,1254291):
                    smaller_page()
                time.sleep((4 if listing and data.get("code") in (fc.ERR_DATA_NOT_READY,1254291) else 1)*2**attempt)
                continue
            if data.get('code')!=0:
                raise fc.FeishuError(f"飞书 API 错误: {data.get('msg')} (code={data.get('code')})",code=data.get('code'))
            return data.get('data',{})

    def close(self):
        if not self._closed:
            self._closed=True
            if self._http_client is not None:
                self._http_client.close()

    def __enter__(self):
        if self._closed:
            raise RuntimeError('shadow_feishu_client_closed')
        return self

    def __exit__(self,*args):
        self.close()

    def page_all(self,path):
        result=[];token=None;seen=set()
        for _ in range(1000):
            data=self.request('GET',path,params={'page_size':100,**({'page_token':token} if token else {})})
            result.extend(data.get('items') or [])
            if data.get('has_more') is False:
                return result
            token=data.get('page_token')
            if not token or token in seen:
                raise ValueError('incomplete_feishu_pagination')
            seen.add(token)
        raise ValueError('feishu_pagination_limit')

    def ensure_base(self,key):
        key=BASE_ALIASES.get(key,key)
        if key not in BASE_NAMES:
            raise ValueError('unknown_shadow_base')
        entry=self.state['bases'].get(key)
        if entry and entry.get('app_token'):
            return entry['app_token']
        if entry:
            raise ValueError('base_create_unknown_readback_required:'+key)
        entry={'name':BASE_NAMES[key],'client_token':str(uuid.uuid4()),'status':'claimed'}
        self.state['bases'][key]=entry;self.checkpoint(self.state)
        try:
            response=self.request('POST','/bitable/v1/apps',params={'client_token':entry['client_token']},
                json={'name':entry['name'],'time_zone':'Asia/Shanghai'})
        except Exception:
            entry['status']='unknown';self.checkpoint(self.state);raise
        entry.update(response.get('app') or response);entry['status']='created';self.checkpoint(self.state)
        return entry['app_token']

    def ensure_tables(self,base_key,specs):
        """Keep exact identities across explicitly catalogued table renames."""
        app=self.ensure_base(base_key);path=f'/bitable/v1/apps/{app}/tables'
        base_key=BASE_ALIASES.get(base_key,base_key)

        def find(spec,existing):
            key=spec['key'];previous=self.state['tables'].get(key)
            aliases=spec.get('previous_names',[])
            if (not isinstance(aliases,list) or any(not isinstance(n,str) or not n.strip() for n in aliases)
                    or len(set(aliases))!=len(aliases) or spec['name'] in aliases):
                raise ValueError('invalid_previous_table_names:'+key)
            if previous:
                if (previous.get('app_token') not in (None,app)
                        or BASE_ALIASES.get(previous.get('base_key'),previous.get('base_key')) not in (None,base_key)):
                    raise ValueError('table_base_identity_changed:'+key)
                pending=previous.get('rename')
                if pending and (pending.get('to')!=spec['name'] or pending.get('from') not in aliases):
                    raise ValueError('table_rename_contract_changed:'+key)
            matches=[]
            for name in [spec['name'],*aliases]:
                named=[t for t in existing if t['name']==name]
                if len(named)>1:
                    raise ValueError('duplicate_remote_table_name:'+name)
                matches.extend(named)
            if len(matches)>1:
                raise ValueError('table_name_transition_ambiguous:'+key)
            if not matches:
                if previous:
                    raise ValueError('owned_table_missing_or_create_unknown:'+key)
                return None
            table=matches[0]
            if previous and previous.get('table_id') not in (None,table['table_id']):
                raise ValueError('table_identity_changed:'+key)
            if table['name']!=spec['name'] and previous and not previous.get('table_id'):
                raise ValueError('owned_table_missing_or_create_unknown:'+key)
            if any(k!=key and t.get('app_token')==app and t.get('table_id')==table['table_id']
                   for k,t in self.state['tables'].items()):
                raise ValueError('table_identity_owned_by_other_key:'+key)
            return table

        def adopt(spec,table):
            self.state['tables'][spec['key']]={'app_token':app,'table_id':table['table_id'],
                'name':spec['name'],'base_key':base_key}

        existing=self.page_all(path)
        missing=[];renames=[];found=[];selected=set();keys=set();names=set()
        for spec in specs:
            key=spec['key']
            if key in keys:
                raise ValueError('duplicate_table_spec_key:'+key)
            if spec['name'] in names:
                raise ValueError('duplicate_table_spec_name:'+spec['name'])
            keys.add(key)
            names.add(spec['name'])
            table=find(spec,existing)
            if table is None:
                missing.append(spec);continue
            if table['table_id'] in selected:
                raise ValueError('table_identity_selected_twice:'+key)
            selected.add(table['table_id'])
            if table['name']==spec['name']:
                found.append((spec,table))
            elif self.state['tables'].get(key,{}).get('rename'):
                # A fresh read still shows the old name. The previous PATCH may
                # remain in flight; never issue another PATCH or create a table.
                raise ValueError('table_rename_unknown_readback_required:'+key)
            else:
                renames.append(spec)
        remote_ids={table['table_id'] for table in existing}
        remote_names={table['name'] for table in existing}
        # A timed-out create can still be in flight. Reserve its slot until an
        # exact ID (or the claimed name before an ID exists) is read back.
        unconfirmed=sum(1 for table in self.state['tables'].values()
            if table.get('app_token')==app
            and (table['table_id'] not in remote_ids if table.get('table_id')
                 else table.get('name') not in remote_names))
        projected_tables=len(existing)+len(missing)+unconfirmed
        if projected_tables>80:
            # Permit bounded continuation of the existing source exceptions
            # directory only. Never move identities or reuse another table.
            logical='route_exceptions'
            parts=self.state.get('table_partitions',{}).get(logical,[])
            def owned_part(k):
                t=self.state['tables'].get(k,{})
                return t.get('app_token')==app and t.get('table_id') in remote_ids
            chain=(base_key=='source' and isinstance(parts,list) and len(parts)>1
                   and parts==[logical]+[f'{logical}__part_{i:03d}' for i in range(2,len(parts)+1)]
                   and all(owned_part(k) for k in parts))
            if not chain or projected_tables>84:
                raise ValueError('shadow_base_capacity_budget_exceeded')
            if missing:
                next_key=f'{logical}__part_{len(parts)+1:03d}'
                parent=self.state['tables'][logical]
                if (unconfirmed or len(missing)!=1 or missing[0]['key']!=next_key
                        or missing[0]['name']!=f"{parent['name']} · 分表 {len(parts)+1}"):
                    raise ValueError('shadow_base_capacity_budget_exceeded')
        if missing:
            # The platform limit includes dashboards and foreign tables. Read
            # it only for new tables; a failed/incomplete GET is never zero.
            dashboard_total=self.request('GET',f'/bitable/v1/apps/{app}/dashboards',
                params={'page_size':1}).get('total')
            if type(dashboard_total) is not int or dashboard_total<0:
                raise ValueError('shadow_dashboard_total_unverified')
            if projected_tables+dashboard_total>100:
                raise ValueError('shadow_base_table_dashboard_limit_exceeded')
        for spec,table in found:
            adopt(spec,table)
        self.checkpoint(self.state)
        for spec in renames:
            key=spec['key'];table=find(spec,existing)
            if table is None:
                raise ValueError('table_rename_source_missing:'+key)
            table_id=table['table_id']
            self.state['tables'][key]={'app_token':app,'table_id':table_id,'name':table['name'],
                'base_key':base_key,'rename':{'from':table['name'],'to':spec['name'],'status':'unknown'}}
            self.checkpoint(self.state)
            failure=None
            try:
                self.request('PATCH',path+'/'+table_id,json={'name':spec['name']})
            except Exception as exc:
                failure=exc
            # Read once even after a timeout. Only the same table ID with the
            # exact new name resolves the pending write; no blind retry loop.
            try:
                existing=self.page_all(path)
                confirmed=find(spec,existing)
                if confirmed is None or confirmed['table_id']!=table_id or confirmed['name']!=spec['name']:
                    raise ValueError('table_rename_unknown_readback_required:'+key)
            except Exception as exc:
                if failure is not None:
                    raise exc from failure
                raise
            adopt(spec,confirmed);self.checkpoint(self.state)
        for start in range(0,len(missing),10):
            chunk=missing[start:start+10]
            for spec in chunk:
                self.state['tables'][spec['key']]={'app_token':app,'name':spec['name'],'status':'claimed'}
            self.checkpoint(self.state)
            try:
                self.request('POST',path+'/batch_create',json={'tables':[
                    {'name':x['name'],'default_view_name':'核对','fields':x['fields']} for x in chunk]})
            except Exception:
                # Readback at next invocation can adopt exact named tables.
                self.checkpoint(self.state);raise
            created=self.page_all(path)
            for spec in chunk:
                table=find(spec,created)
                if not table or table['name']!=spec['name']:
                    raise ValueError('create_table_readback_missing:'+spec['name'])
                adopt(spec,table)
            self.checkpoint(self.state)
        return {s['key']:self.state['tables'][s['key']] for s in specs}

    def table_path(self,key):
        t=self.state['tables'][key]
        return f'/bitable/v1/apps/{t["app_token"]}/tables/{t["table_id"]}'

    def fields(self,key):
        return {f['field_name']:f for f in self.page_all(self.table_path(key)+'/fields')}

    def ensure_field(self,key,spec):
        current=self.fields(key).get(spec['field_name'])
        if current:
            if current['type']!=spec['type']:
                raise ValueError('field_type_changed:'+spec['field_name'])
            if spec['type']==20 and current.get('property',{}).get('formula_expression')!=spec.get('property',{}).get('formula_expression'):
                raise ValueError('formula_changed:'+spec['field_name'])
            return current
        return self.request('POST',self.table_path(key)+'/fields',json=spec)['field']

    def records_by_ids(self,key,record_ids):
        """Fresh complete rows for a known write receipt, never an old-row merge."""
        ids=list(record_ids)
        if (len(set(ids))!=len(ids) or any(not isinstance(i,str) or not i for i in ids)):
            raise ValueError('invalid_readback_record_ids')
        result=[]
        for offset in range(0,len(ids),100):
            chunk=ids[offset:offset+100]
            data=self.request('POST',self.table_path(key)+'/records/batch_get',json={'record_ids':chunk})
            rows=data.get('records')
            if (data.get('absent_record_ids') or data.get('forbidden_record_ids')
                    or not isinstance(rows,list) or len(rows)!=len(chunk)
                    or any(not isinstance(r,dict) or not isinstance(r.get('fields'),dict) for r in rows)
                    or {r.get('record_id') for r in rows}!=set(chunk)):
                raise ValueError('targeted_record_readback_incomplete')
            result.extend(rows)
        return result

    def records(self,key,*,columns=None):
        # Input barriers read all controlled cells without fetching the formula
        # history. Formula verification explicitly requests the current aliases.
        from urllib.parse import urlencode
        names=self.input_columns.get(key) if columns is None else columns
        projection={}
        if names and {"记录编号","批次"}<=set(names):
            value=json.dumps(sorted(set(names)),ensure_ascii=False,separators=(",",":"))
            if len(urlencode({"field_names":value}))<=6000:
                projection={"field_names":value}
        # Stay on the same dedicated connection pool and timeout policy.
        result=[];token=None;seen_tokens=set();seen_records=set();expected_total=None
        for _ in range(1000):
            data=self.request('GET',self.table_path(key)+'/records',
                params={'page_size':500,**projection,**({'page_token':token} if token else {})})
            if not isinstance(data,dict) or type(data.get('has_more')) is not bool:
                raise fc.FeishuError('invalid_pagination_metadata: explicit has_more required')
            if 'total' in data:
                total=data['total']
                if type(total) is not int or total<0 or (expected_total is not None and expected_total!=total):
                    raise fc.FeishuError('invalid_pagination_total')
                expected_total=total
            if not result and data.get('items') is None and data.get('total')==0 and not data['has_more']:
                return []
            if not isinstance(data.get('items'),list):
                raise fc.FeishuError('invalid_pagination_items')
            for item in data['items']:
                rid=item.get('record_id') if isinstance(item,dict) else None
                if not rid or rid in seen_records:
                    raise fc.FeishuError('invalid_pagination_identity: missing or repeated record')
                seen_records.add(rid)
                result.append({'record_id':rid,'fields':item.get('fields',{}),
                    'last_modified_time':item.get('last_modified_time')})
            if not data['has_more']:
                if expected_total is not None and len(result)!=expected_total:
                    raise fc.FeishuError('invalid_pagination_total_mismatch')
                return result
            token=data.get('page_token')
            if not isinstance(token,str) or not token.strip() or token in seen_tokens:
                raise fc.FeishuError('invalid_pagination_token: missing or repeated next token')
            seen_tokens.add(token)
        raise fc.FeishuError('pagination_limit_exceeded: refusing incomplete table')

    def notes_records(self,key):
        """Read only note/identity columns; clearing a note is still observed."""
        result=[];token=None;seen_tokens=set();seen_records=set();expected_total=None
        human_col='人工指定模式' if key.split('__part_',1)[0]=='calculation_02' else '你的备注'
        for _ in range(1000):
            params={'page_size':500,'field_names':json.dumps(['记录编号','批次',human_col],ensure_ascii=False)}
            if token:params['page_token']=token
            response=self.request('GET',self.table_path(key)+'/records',params=params)
            if type(response.get('has_more')) is not bool:
                raise ValueError('notes_pagination_metadata_missing')
            if 'total' in response:
                total=response['total']
                if type(total) is not int or total<0 or (expected_total is not None and total!=expected_total):
                    raise ValueError('notes_pagination_total_changed_or_invalid')
                expected_total=total
            items=response.get('items')
            if items is None and response.get('total')==0 and response['has_more'] is False and not result:
                return []
            if not isinstance(items,list):
                raise ValueError('notes_pagination_items_missing')
            for row in items:
                identity=row.get('record_id')
                if not identity or identity in seen_records:
                    raise ValueError('notes_pagination_duplicate_or_missing_record')
                seen_records.add(identity);result.append(row)
            if not response['has_more']:
                if expected_total is not None and len(result)!=expected_total:
                    raise ValueError('notes_pagination_total_mismatch')
                return result
            token=response.get('page_token')
            if not isinstance(token,str) or not token.strip() or token in seen_tokens:
                raise ValueError('notes_pagination_token_invalid')
            seen_tokens.add(token)
        raise ValueError('notes_pagination_limit')

    def append_records(self,key,rows,*,identity='记录编号'):
        """Idempotent immutable rows. Never update human notes or retry unknown creates."""
        validate_numeric_rows(rows)
        existing={};all_records=self.records(key)
        for record in all_records:
            ident=scalar(record['fields'].get(identity))
            if not ident:
                continue
            if ident in existing:
                raise ValueError('duplicate_remote_record:'+str(ident))
            existing[ident]=record
        missing=[];ids={}
        unresolved=set()
        for operation in self.state['operations'].values():
            if operation.get('state')=='unknown' and operation.get('table')==key:
                unresolved.update(operation.get('identities',[]))
        for row in rows:
            ident=row[identity]
            if ident in ids:
                raise ValueError('duplicate_input_record:'+str(ident))
            record=existing.get(ident)
            if record:
                # Financial inputs are immutable. Format normalization only.
                for name,value in row.items():
                    if name=='你的备注':
                        continue
                    actual=scalar(record['fields'].get(name))
                    if isinstance(value,(int,float)) and not isinstance(value,bool):
                        equal=actual is not None and Decimal(str(actual))==Decimal(str(value))
                    else:
                        equal=actual==value or (value=='' and actual is None)
                    if not equal:
                        raise ValueError('immutable_remote_row_changed:'+str(ident)+':'+name)
                ids[ident]=record['record_id']
            else:
                if ident in unresolved:
                    raise ValueError('record_create_unknown_not_replayed:'+str(ident))
                ids[ident]=None;missing.append(row)
        for start in range(0,len(missing),500):
            chunk=missing[start:start+500]
            operation=key+':'+digest(chunk)
            previous=self.state['operations'].get(operation)
            if previous and previous.get('state')=='unknown':
                raise ValueError('record_create_unknown_not_replayed:'+key)
            self.state['operations'][operation]={'state':'unknown','table':key,'identities':[r[identity] for r in chunk],'count':len(chunk)};self.checkpoint(self.state)
            response=self.request('POST',self.table_path(key)+'/records/batch_create',
                json={'records':[{'fields':r} for r in chunk]})
            created=response.get('records') or []
            if len(created)!=len(chunk):
                raise ValueError('record_create_incomplete')
            for source,record in zip(chunk,created):
                if scalar(record.get('fields',{}).get(identity))!=source[identity]:
                    raise ValueError('record_create_identity_mismatch')
                ids[source[identity]]=record['record_id']
            self.state['operations'][operation]={'state':'complete','count':len(chunk)};self.checkpoint(self.state)
        return ids

    def fixed_view(self,key,batch_id,*,visible_fields=None):
        fields=self.fields(key); views=self.page_all(self.table_path(key)+'/views')
        name='版本 '+str(batch_id)
        matches=[v for v in views if v['view_name']==name]
        if len(matches)>1:
            raise ValueError('duplicate_version_view')
        if matches:
            view=matches[0]
        else:
            if len(views)>=190:
                raise ValueError('version_view_capacity_archive_required')
            view=self.request('POST',self.table_path(key)+'/views',json={'view_name':name,'view_type':'grid'})['view']
        props={'filter_info':{'conjunction':'and','conditions':[{'field_id':fields['批次']['field_id'],
            'operator':'is','value':json.dumps([str(batch_id)]),'field_type':1}]}}
        if visible_fields:
            props['hidden_fields']=[f['field_id'] for name,f in fields.items() if name not in visible_fields and not f.get('is_primary')]
        self.request('PATCH',self.table_path(key)+'/views/'+view['view_id'],json={'property':props})
        # A link alone is not acceptance: read back persisted filter.
        readback=self.request('GET',self.table_path(key)+'/views/'+view['view_id'])['view']
        info=readback.get('property',{}).get('filter_info',{})
        actual=info.get('conditions',[])
        def exact_condition(c):
            try:
                values=json.loads(c.get('value','null'))
            except (TypeError,ValueError):
                return False
            return c.get('field_id')==fields['批次']['field_id'] and c.get('operator')=='is' and values==[str(batch_id)]
        if info.get('conjunction')!='and' or info.get('condition_omitted') or len(actual)!=1 or not all(exact_condition(c) for c in actual):
            raise ValueError('version_filter_readback_failed')
        t=self.state['tables'][key]
        return f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}&view={view["view_id"]}'


RESULT_FIELDS=[field('内容/订单'),field('日期'),field('金额',2,formatter='0.00'),field('分类'),field('处理结果'),
    field('你的备注'),field('记录编号'),field('批次'),field('来源编号'),field('详情')]
VISIBLE_RESULT_FIELDS={'内容/订单','日期','金额','分类','处理结果','你的备注'}
