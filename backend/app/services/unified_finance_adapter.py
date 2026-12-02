"""Feishu formula execution and sealed readable result projection."""
from __future__ import annotations

import copy
import gzip
import json
from decimal import Decimal
from pathlib import Path

from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_feishu import ShadowFeishu, digest, scalar, validate_numeric_rows
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_projection import project
from app.services.unified_finance_schema import physical_specs
from app.services.unified_finance_directory import (
    DIRECTORY_FIELDS, directory_rows, display_plan, foundation_rows, project_table,
)
from app.services.unified_finance_rolling import RollingShadowFeishu, archive_batch


class UnifiedFinanceFeishuAdapter:
    def __init__(self,credential_db,*,bootstrap=None,binding_callback=None,
                 persistent_state=None,persist_state=None,archive_root=None,partitioned_checkpoint=False):
        self.credential_db=credential_db;self.bootstrap=bootstrap;self.binding_callback=binding_callback
        self.persistent_state=persistent_state;self.persist_state=persist_state
        self.partitioned_checkpoint=partitioned_checkpoint
        self.archive_root=Path(archive_root) if archive_root else None
        self._plans={}
        self.prepared_batch_id=None
        self._clients=[];self._closed=False

    def close(self):
        self._closed=True
        first_error=None
        for client in self._clients:
            try:
                client.close()
            except Exception as exc:
                first_error=first_error or exc
        self._clients=[]
        if first_error is not None:
            raise first_error

    def client(self,state,checkpoint):
        if self._closed:
            raise RuntimeError('unified_finance_adapter_closed')
        if self.persistent_state is not None:
            if self.archive_root is None or self.persist_state is None:
                raise ValueError('rolling_workspace_requires_persistent_archive')
            def save(workspace, *, dirty_table=None):
                if self.partitioned_checkpoint:
                    from app.services.unified_finance_checkpoint import RECEIPT_SCHEMA
                    receipt=self.persist_state(workspace,dirty_table=dirty_table)
                    if (not isinstance(receipt,dict) or receipt.get('schema')!=RECEIPT_SCHEMA
                            or not isinstance(receipt.get('workspace_state_hash'),str)
                            or len(receipt['workspace_state_hash'])!=64
                            or type(receipt.get('revision')) is not int or receipt['revision']<=0):
                        raise ValueError('partitioned_checkpoint_receipt_invalid')
                    summary={k:receipt[k] for k in ('workspace_state_hash','revision','manifest_sha256','workspace_hash_scheme')}
                else:
                    self.persist_state(workspace)
                    summary={'workspace_state_hash':digest(workspace)}
                # Large per-row ownership maps stay in the shared durable file,
                # not copied into every pipeline checkpoint/SQLite run payload.
                checkpoint({**summary,'tables':copy.deepcopy(workspace.get('tables',{}))})
            save.supports_dirty_table=True
            def archived(batch_id):
                proof=self.persistent_state.get('archives',{}).get(str(batch_id))
                path=self.archive_root/'archives'/(str(int(batch_id))+'.json.gz')
                if not proof or not path.is_file():
                    raise ValueError('previous_batch_archive_missing')
                # Archive hashes were verified on creation; re-check when a
                # previous version is about to be retired after a restart.
                if str(batch_id) not in checked:
                    with gzip.open(path,'rt',encoding='utf-8') as stream:
                        if digest(json.load(stream))!=proof['sha256']:
                            raise ValueError('previous_batch_archive_changed')
                    checked.add(str(batch_id))
            checked=set()
            client=RollingShadowFeishu(self.credential_db,self.persistent_state,save,archive_check=archived)
            self._clients.append(client)
            return client
        if not state and self.bootstrap:
            state.update(copy.deepcopy(self.bootstrap));checkpoint(state)
        client=ShadowFeishu(self.credential_db,state,checkpoint)
        self._clients.append(client)
        return client

    def _plan(self,client,snapshot,result,batch):
        from app.services import unified_finance_formula_extensions as ext
        catalog=get_catalog()
        specs=physical_specs(catalog)
        for key in dict.fromkeys(s['base_key'] for s in specs):
            client.ensure_tables(key,[s for s in specs if s['base_key']==key])
        # Feishu batch_create creates the table shell but can omit supplied
        # fields. Explicitly inspect every planned schema before inserting data.
        prepared_fields={}
        for position,spec in enumerate(specs,1):
            current=client.fields(spec['key'])
            prepared_fields[spec['key']]=current
            for column in spec['fields']:
                found=current.get(column['field_name'])
                if found and found['type']!=column['type']:
                    raise ValueError('owned_field_type_changed:'+spec['key']+':'+column['field_name'])
                if not found:
                    response=client.request('POST',client.table_path(spec['key'])+'/fields',json=column)
                    created=response.get('field',{})
                    if created.get('field_name')!=column['field_name'] or created.get('type')!=column['type']:
                        raise ValueError('owned_field_create_readback_failed')
                    current[column['field_name']]=created
            if position%10==0 or position==len(specs):
                client.state['schema_progress']={'verified_tables':position,'total_tables':len(specs),'last_table':spec['key']}
                client.checkpoint(client.state)
        calc=FormulaCalculation(client,batch.id,prepared_fields=prepared_fields)
        ext.install_extension_inputs(calc)
        from app.services.unified_finance_inventory import install_inventory_formulas
        from app.services.unified_finance_inventory_bridge import install_inventory_bridge
        install_inventory_formulas(calc)
        install_inventory_bridge(calc)
        calc.install()
        ext.install_extensions(calc)
        inputs={k:v['records'] for k,v in calc.write_inputs(result,write=False).items()}
        for key,rows in ext.build_extension_rows(calc,result,snapshot).items():
            merged={r['记录编号']:r for r in inputs.get(key,[])}
            for row in rows:
                identity=row['记录编号']
                original=merged.get(identity,{})
                if any(name in original and original[name]!=value for name,value in row.items()):
                    raise ValueError('extension_input_conflict:'+identity)
                merged[identity]={**original,**row}
            inputs[key]=list(merged.values())
        expected=calc.expected_values(result);expected.update(ext.expected_extension_values(calc,result))
        sealed={s['table_key']:project_table(s,snapshot,result,batch.id) for s in catalog['tables']}
        supports=foundation_rows(snapshot,result,batch.id,catalog=catalog)
        if set(supports)&set(inputs):
            raise ValueError('formula_support_projection_overlap')
        sealed.update(supports)
        # Publication is a result of verification, so it cannot be an input to
        # its own sealed hash. The runtime writes this operational receipt last.
        sealed.pop('control_04',None)
        sealed.pop('control_06',None)
        specs_by_key={s['key']:s for s in specs}
        bindings={key:{'table_id':t['table_id'],'base_id':t['app_token'],
            'feishu_url':f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}',
            'verified':True} for key,t in client.state['tables'].items() if t.get('table_id')}
        if isinstance(client,RollingShadowFeishu):
            for key,binding in bindings.items():
                binding['feishu_url']=client.current_view_url(key)
        directories=directory_rows(catalog,bindings,snapshot,result,batch.id,
            support_rows=supports,formula_inputs=inputs)
        for key in directories:
            existing=calc.prepare_fields(key)
            for spec in DIRECTORY_FIELDS:
                if spec['field_name'] not in existing:
                    calc.ensure_input_field(key,spec)
        sealed.update(directories)
        month_keys={s['table_key'] for s in catalog['tables']+catalog['support_tables'] if s.get('dataset')=='months'}|{'calculation_04'}
        # API-created tables have an additional primary text field. Give it a
        # meaningful label/value, rather than exposing an empty first column.
        for key,rows in {**inputs,**sealed}.items():
            fields=calc.prepare_fields(key)
            primary=next((f for f in fields.values() if f.get('is_primary')),None)
            if primary and primary['type']==1:
                name=primary['field_name']
                desired_primary='期间' if key in month_keys else '名称'
                if name in ('多行文本','名称') and name!=desired_primary and desired_primary not in fields:
                    renamed=client.request('PUT',client.table_path(key)+'/fields/'+primary['field_id'],
                        json={'field_name':desired_primary,'type':1})['field']
                    fields.pop(name)
                    fields[desired_primary]={**primary,**renamed}
                    name=desired_primary
                for row in rows:
                    row.setdefault(name,str(row.get('内容/订单') or row.get('月份') or row['记录编号']))
        contract={'formula_hash':digest(calc.formulas),'input_set_hash':digest(inputs),
                  'formula_set_hash':digest(expected),'sealed_set_hash':digest(sealed)}
        return {'calc':calc,'inputs':inputs,'expected':expected,'sealed':sealed,'contract':contract,
                'catalog':catalog,'specs_by_key':specs_by_key}

    def prepare(self,*,snapshot,result,batch,state,checkpoint):
        self.prepared_batch_id=batch.id
        client=self.client(state,checkpoint)
        plan=self._plan(client,snapshot,result,batch)
        for rows in {**plan['inputs'],**plan['sealed']}.values():
            validate_numeric_rows(rows)
        if self.archive_root:
            proof=archive_batch(self.archive_root,batch.id,{'snapshot':snapshot,'result':result,
                'formulas':plan['calc'].formulas,'inputs':plan['inputs'],'expected':plan['expected'],
                'sealed':plan['sealed'],'contract':plan['contract']})
            client.state.setdefault('archives',{})[str(batch.id)]=proof
            client.checkpoint(client.state)
        self._plans[batch.id]=plan
        return plan['contract']

    def _readback(self,client,key,wanted,batch_id):
        expected={row['记录编号']:row for row in wanted};actual={}
        controlled_numbers={name for name,f in client.fields(key).items() if f['type']==2}
        for record in client.records(key):
            f=record['fields']
            if scalar(f.get('批次'))!=str(batch_id):
                continue
            ident=scalar(f.get('记录编号'))
            if ident in actual:
                raise ValueError('duplicate_sealed_row:'+key)
            actual[ident]=f
        if set(expected)!=set(actual):
            raise ValueError('external_row_set_mismatch:'+key)
        output=[]
        for ident,row in expected.items():
            for name in controlled_numbers-set(row):
                if actual[ident].get(name) not in (None,'',[]):
                    raise ValueError('unexpected_external_amount:'+key+':'+name)
            normalized={}
            for name,value in row.items():
                got=scalar(actual[ident].get(name))
                if name=='你的备注':
                    # Notes belong to the person; they do not enter a sealed amount hash.
                    normalized[name]='';continue
                if type(value) in (int,float):
                    if got is None or Decimal(str(got))!=Decimal(str(value)):
                        raise ValueError('external_amount_readback_mismatch:'+key)
                    normalized[name]=value
                else:
                    if got is None and value=='':
                        got=''
                    if got!=value:
                        raise ValueError('external_value_readback_mismatch:'+key)
                    normalized[name]=got
            output.append(normalized)
        return output

    def execute(self,*,snapshot,result,batch,state,checkpoint):
        from app.services import unified_finance_formula_extensions as ext
        plan=self._plans.get(batch.id)
        if plan is None:
            raise ValueError('external_prepare_required')
        calc=plan['calc'];client=calc.client
        for key,rows in plan['inputs'].items():
            client.append_records(key,rows)
        input_readback={k:self._readback(client,k,rows,batch.id) for k,rows in plan['inputs'].items()}
        if digest(input_readback)!=plan['contract']['input_set_hash']:
            raise ValueError('input_manifest_readback_mismatch')
        verification=calc.verify(result,extra_expected=ext.expected_extension_values(calc,result),
            known_flags=getattr(ext,'KNOWN_FLAGS',{}))
        if verification['state']!='passed':
            return verification
        # Re-read formulas after calculation; edits cannot pass on stale metadata.
        for key in {s.split(':')[0] for s in calc.formulas}:
            current=client.fields(key)
            for identity,expression in calc.formulas.items():
                table,name=identity.split(':',1)
                if table==key and current.get(name,{}).get('property',{}).get('formula_expression')!=expression:
                    raise ValueError('formula_changed_during_calculation')
        actual_sealed={};bindings={}
        report_year=int(snapshot.get('year') or str((snapshot.get('months') or [snapshot['as_of']])[0])[:4])
        history=result.get('datasets',{}).get('historical_months',result.get('datasets',{}).get('months',[]))
        years=sorted({int(row['month'][:4]) for row in history})
        def current_view(key,visible,monthly=False):
            if monthly and '期间' in client.fields(key):
                visible=set(visible)|{'期间'};visible.discard('月份')
            if not monthly or not isinstance(client,RollingShadowFeishu):
                return client.fixed_view(key,batch.id,visible_fields=visible)
            url=client.fixed_view(key,batch.id,visible_fields=visible,year=report_year)
            for value in years:
                client.fixed_view(key,batch.id,visible_fields=visible,year=value,view_name=f'{value}年')
            return url
        table_specs={s['table_key']:s for s in plan['catalog']['tables']+plan['catalog'].get('support_tables',[])}
        # Formula and operand tables also get a current-version view/binding.
        for key in plan['inputs']:
            fields=client.fields(key)
            visible={name for name,f in fields.items() if f['type'] in (2,20)}|{'名称','内容/订单','月份','订单编号','分类'}
            url=current_view(key,visible,monthly=key=='calculation_04')
            table=client.state['tables'][key]
            bindings[key]={'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True}
        for key,rows in plan['sealed'].items():
            spec=table_specs.get(key,plan.get('specs_by_key',{}).get(key,{'key':key}))
            client.append_records(key,rows)
            actual_sealed[key]=self._readback(client,key,rows,batch.id)
            fields=client.fields(key)
            visible=set(display_plan(spec,fields)['visible_fields'])
            if '名称' in fields:
                visible.add('名称');visible.discard('内容/订单')
            url=current_view(key,visible,monthly=spec.get('dataset')=='months')
            table=client.state['tables'][key]
            bindings[key]={'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True}
            if isinstance(client,RollingShadowFeishu) and spec.get('allowed_note') and not spec.get('read_only'):
                owned=client.state.get('rolling',{}).get(key,{}).get('rows',{})
                if any(str(r['batch_id'])!=str(batch.id) for r in owned.values()):
                    bindings[key]['retained_notes_url']=client.retained_notes_view(key,visible_fields=visible)
        if digest(actual_sealed)!=plan['contract']['sealed_set_hash']:
            raise ValueError('sealed_manifest_readback_mismatch')
        # Result projections can take minutes. An editor may change an input or
        # an early result while later tabs are being written. Recheck the whole
        # input/formula/result contract at the end, before publishing any link.
        final_inputs={k:self._readback(client,k,rows,batch.id) for k,rows in plan['inputs'].items()}
        if digest(final_inputs)!=plan['contract']['input_set_hash']:
            raise ValueError('input_changed_during_projection')
        final_verification=calc.verify(result,extra_expected=ext.expected_extension_values(calc,result),
            known_flags=getattr(ext,'KNOWN_FLAGS',{}))
        if final_verification['state']!='passed':
            return final_verification
        for key in {s.split(':')[0] for s in calc.formulas}:
            current=client.fields(key)
            for identity,expression in calc.formulas.items():
                table,name=identity.split(':',1)
                if table==key and current.get(name,{}).get('property',{}).get('formula_expression')!=expression:
                    raise ValueError('formula_changed_during_projection')
        final_sealed={k:self._readback(client,k,rows,batch.id) for k,rows in plan['sealed'].items()}
        if digest(final_sealed)!=plan['contract']['sealed_set_hash']:
            raise ValueError('result_changed_during_projection')
        if self.binding_callback:
            self.binding_callback(bindings)
        if self.archive_root:
            verification_path=self.archive_root/'archives'/(str(batch.id)+'.verification.json')
            payload={**plan['contract'],'state':'passed','difference_count':0,
                     'checked_fields':verification['checked_fields'],'table_count':len(bindings)}
            if verification_path.exists() and json.loads(verification_path.read_text(encoding='utf-8'))!=payload:
                raise ValueError('immutable_readback_receipt_changed')
            temporary=verification_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload,ensure_ascii=False,sort_keys=True),encoding='utf-8')
            temporary.replace(verification_path)
        return {**plan['contract'],'state':'passed','difference_count':0,
                'source_hash':batch.source_manifest['fingerprint'],'result_set_hash':batch.result_hash,
                'checked_fields':verification['checked_fields'],'table_count':len(bindings),'mode':'shadow'}

    def finalize_cases(self,receipt,rows):
        """Operational follow-up is separate from the immutable financial result."""
        from app.services.unified_finance_cases import projection
        batch_id=receipt.get('batch_id')
        if not batch_id or receipt.get('state') not in ('published','verified_preview','financial_blocked'):
            return None
        client=self._plans[batch_id]['calc'].client if batch_id in self._plans else self.client({},lambda value:None)
        key='control_06';values=projection(rows,batch_id)
        fields=client.fields(key)
        primary=next((f for f in fields.values() if f.get('is_primary') and f['type']==1),None)
        if primary:
            for row in values:row.setdefault(primary['field_name'],row['内容/订单'])
        client.append_records(key,values);self._readback(client,key,values,batch_id)
        url=client.fixed_view(key,batch_id,visible_fields={'名称','内容/订单','日期','分类','处理结果'})
        table=client.state['tables'][key]
        binding={key:{'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True}}
        if self.binding_callback:self.binding_callback(binding)
        return binding[key]

    def finalize_status(self,receipt):
        """Publish only the actual new-workspace terminal receipt, never a plan."""
        batch_id=receipt.get('batch_id')
        if not batch_id:
            return None
        if batch_id in self._plans:
            client=self._plans[batch_id]['calc'].client
        elif self.persistent_state is not None:
            # A completed batch may return without prepare after a process
            # restart. Recover its unknown status write through the same
            # durable ownership ledger; never blindly create another row.
            client=self.client({},lambda value:None)
        else:
            raise ValueError('status_finalization_requires_durable_workspace')
        labels={'published':'新并行结果已复核并发布；旧账未切换',
                'financial_blocked':'飞书公式复核通过；具体未核项目保留在异常表',
                'verified_preview':'本批复核通过，保留为预览',
                'stale_source':'资料或备注中途变化，本批未发布',
                'verification_failed':'本批有明确差异，未发布',
                'failed':'本批运行失败，原已验结果保留'}
        key='control_04'
        row={'内容/订单':'当前核对状态','日期':str(receipt.get('cutoff') or ''),
             '分类':'并行核对回执','处理结果':labels.get(receipt.get('state'),'本批尚未完成'),
             '记录编号':f'{batch_id}:publication:status','批次':str(batch_id),'来源编号':str(batch_id),
             '详情':json.dumps({k:receipt.get(k) for k in ('state','batch_id','published','exception_count','blocking_count','error_code')},ensure_ascii=False)}
        fields=client.fields(key)
        primary=next((f for f in fields.values() if f.get('is_primary') and f['type']==1),None)
        if primary:row.setdefault(primary['field_name'],'当前核对状态')
        client.append_records(key,[row]);self._readback(client,key,[row],batch_id)
        url=client.fixed_view(key,batch_id,visible_fields={'名称','内容/订单','日期','分类','处理结果'})
        table=client.state['tables'][key]
        binding={key:{'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True}}
        if self.binding_callback:self.binding_callback(binding)
        return binding[key]
