"""Feishu formula execution and sealed readable result projection."""
from __future__ import annotations

import copy
import json
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_feishu import ShadowFeishu, digest, scalar, validate_numeric_rows, read_many
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_projection import project
from app.services.unified_finance_schema import physical_specs
from app.services.unified_finance_directory import (
    DIRECTORY_FIELDS, directory_rows, display_plan, foundation_rows, project_table, split_long_details,
)
from app.services.unified_finance_rolling import RollingShadowFeishu, archive_batch, archive_status_record
from app.services.unified_finance_hash import archive_digest
from app.services.unified_finance_sharding import (
    parts_for, plan_table, split_rows, append_logical, append_sets, read_union,
)


from app.services.unified_finance_calculation_center import SUMMARY_DISPLAY

HUMAN_VIEWS = {
    'calculation_19': ({'起点','终点','账户','核对状态'}, {'起点余额','终点余额','余额变动','期间流水净额','余额核对差额'}),
    'calculation_18': ({'类别','库存组','订单编号'}, {'库存核算金额'}),
    'calculation_16': ({'日期','账户','流水编号','收支类型','内容/订单','原件状态','资金状态','收支方向'}, {'收支金额'}),
    'calculation_17': ({'月份','核对状态'}, {'流水笔数','流入','流出','流水净增','内部划转净额','扣除划转后','账面利润','现金与利润差额'}),
    'calculation_03': ({'月份'}, set(SUMMARY_DISPLAY)),
    'calculation_04': ({'月份'}, set(SUMMARY_DISPLAY)),
    'calculation_10': ({'月份','分类组'}, {'应扣费用'}),
    'foundation_25': ({'内容/订单','付款月份','分类组','处理结果'}, {'待核金额'}),
    'calculation_11': ({'月份','订单编号','采购单号','配件分项','处理结果'}, {'整票金额','本期分摊总额','本单分摊'}),
}


def current_finance_columns(calc, key, fields):
    labels, amounts = HUMAN_VIEWS[key]
    active = {calc.actual_formula_name(key, name) for name in amounts}
    if not active.issubset(fields):
        raise ValueError('current_display_formula_missing:' + key)
    return (labels & fields.keys()) | active


class UnifiedFinanceFeishuAdapter:
    def __init__(self,credential_db,*,bootstrap=None,binding_callback=None,
                 persistent_state=None,persist_state=None,archive_root=None,partitioned_checkpoint=False,
                 incremental_working_set=False,read_concurrency=1):
        self.credential_db=credential_db;self.bootstrap=bootstrap;self.binding_callback=binding_callback
        self.persistent_state=persistent_state;self.persist_state=persist_state
        self.partitioned_checkpoint=partitioned_checkpoint
        self.incremental_working_set=incremental_working_set
        self.read_concurrency=read_concurrency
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
        self._plans.clear()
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
                    if archive_digest(path)!=proof['sha256']:
                        raise ValueError('previous_batch_archive_changed')
                    checked.add(str(batch_id))
            checked=set()
            client=RollingShadowFeishu(self.credential_db,self.persistent_state,save,archive_check=archived,
                status_archive=lambda prior,record:archive_status_record(self.archive_root,prior,record))
            client.read_concurrency=self.read_concurrency
            self._clients.append(client)
            return client
        if not state and self.bootstrap:
            state.update(copy.deepcopy(self.bootstrap));checkpoint(state)
        client=ShadowFeishu(self.credential_db,state,checkpoint)
        client.read_concurrency=self.read_concurrency
        self._clients.append(client)
        return client

    def _plan(self,client,snapshot,result,batch):
        from app.services import unified_finance_formula_extensions as ext
        catalog=get_catalog()
        working = isinstance(client,RollingShadowFeishu) and (self.incremental_working_set or client.working_set)
        if working:
            client.working_set=True
            client.write_batch_id=int(batch.id)
            client.state['incremental_working_set_v1']={'version':1}
        physical_batch=client.record_batch_for('calculation_01',batch.id) if working else batch.id
        def working_rows(key, rows):
            if working and client.uses_working_set(key):
                for row in rows:
                    prefix=str(row['批次'])+':'
                    if not str(row['记录编号']).startswith(prefix):
                        raise ValueError('working_set_projection_identity_invalid')
                    row['记录编号']=str(physical_batch)+':'+row['记录编号'][len(prefix):]
                    row['批次']=str(physical_batch)
            return rows
        specs=physical_specs(catalog)
        for key in dict.fromkeys(s['base_key'] for s in specs):
            client.ensure_tables(key,[s for s in specs if s['base_key']==key])
        # Feishu batch_create creates the table shell but can omit supplied
        # fields. Explicitly inspect every planned schema before inserting data.
        prepared_fields=dict(read_many(client,[s['key'] for s in specs],lambda reader,key:reader.fields(key)))
        for position,spec in enumerate(specs,1):
            current=prepared_fields[spec['key']]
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
        def calculation(topology,fields):
            from app.services.unified_finance_formula_topology import topology_generation
            # Unpartitioned workspaces may already have immutable formulas.
            # Allocate versioned fields even while every source fits one table.
            if not topology and isinstance(client, RollingShadowFeishu):
                topology = {"foundation_04":["foundation_04"]}
            value=FormulaCalculation(client,physical_batch,prepared_fields=fields,
                table_parts=topology or None,formula_generation=topology_generation(topology) if topology else None)
            ext.install_extension_inputs(value)
            from app.services.unified_finance_inventory import install_inventory_formulas
            from app.services.unified_finance_inventory_bridge import install_inventory_bridge
            install_inventory_formulas(value)
            install_inventory_bridge(value)
            value.install()
            ext.install_extensions(value)
            return value
        def input_rows(calc):
            values={k:v['records'] for k,v in calc.write_inputs(result,write=False).items()}
            for key,rows in ext.build_extension_rows(calc,result,snapshot).items():
                merged={r['记录编号']:r for r in values.get(key,[])}
                for row in rows:
                    identity=row['记录编号']
                    original=merged.get(identity,{})
                    if any(name in original and original[name]!=value for name,value in row.items()):
                        raise ValueError('extension_input_conflict:'+identity)
                    merged[identity]={**original,**row}
                values[key]=list(merged.values())
            return values
        prior_topology=client.state.get('formula_partition_topology',{})
        calc=calculation(prior_topology,prepared_fields)
        inputs=input_rows(calc)
        sealed={s['table_key']:working_rows(s['table_key'],project_table(s,snapshot,result,batch.id)) for s in catalog['tables']}
        supports=foundation_rows(snapshot,result,batch.id,catalog=catalog)
        for key,rows in supports.items():working_rows(key,rows)
        if set(supports)&set(inputs):
            raise ValueError('formula_support_projection_overlap')
        sealed.update(supports)
        # Publication is a result of verification, so it cannot be an input to
        # its own sealed hash. The runtime writes this operational receipt last.
        sealed.pop('control_04',None)
        sealed.pop('control_06',None)
        specs_by_key={s['key']:s for s in specs}
        if isinstance(client,RollingShadowFeishu):
            for key,rows in {**inputs,**sealed}.items():
                plan_table(client,specs_by_key[key],rows)
            from app.services.unified_finance_formula_topology import FORMULA_LOGICAL_TABLES
            topology={key:parts_for(client.state,key) for key in inputs if key in FORMULA_LOGICAL_TABLES
                      if len(parts_for(client.state,key))>1}
            if topology!=prior_topology:
                # New physical sources require a new formula generation. Old
                # columns stay intact, including already published formulas.
                calc=calculation(topology,calc.physical_fields)
                inputs=input_rows(calc)
                client.state['formula_partition_topology']=topology
                client.checkpoint(client.state)
        expected=calc.expected_values(result)
        for table_key,table_rows in ext.expected_extension_values(calc,result).items():
            target=expected.setdefault(table_key,{})
            for rec_id,fields_map in table_rows.items():
                target.setdefault(rec_id,{}).update(fields_map)
        from app.services.unified_finance_calculation_center import formula_register
        from app.services.unified_finance_directory import _fields
        sealed['control_07'] = working_rows('control_07', [
            {**_fields(row,'control_07',batch.id),'计算方式':row['formula']}
            for row in result['datasets'].get('calculation_policies',[]) + formula_register(calc)])
        if isinstance(client,RollingShadowFeishu):
            plan_table(client,specs_by_key['control_07'],sealed['control_07'])
        bindings={key:{'table_id':t['table_id'],'base_id':t['app_token'],
            'feishu_url':f'https://my.feishu.cn/base/{t["app_token"]}?table={t["table_id"]}',
            'verified':True} for key,t in client.state['tables'].items() if t.get('table_id')}
        if isinstance(client,RollingShadowFeishu):
            for key,binding in bindings.items():
                binding['feishu_url']=client.current_view_url(key)
            from app.services.unified_finance_partition_directory import prepare_partition_navigation, prepare_case_navigation
            parts={key:parts_for(client.state,key) for key in {**inputs,**sealed}}
            counts={physical:len(values) for key,rows in {**inputs,**sealed}.items()
                    for physical,values in split_rows(client,key,rows).items()}
            navigation=prepare_partition_navigation(client,catalog,parts,batch.id,counts)
            bindings.update(navigation['bindings_override'])
            sealed.update(navigation['sealed_tables'])
            # Case rows are written after the independent freshness check, so
            # their navigation has its own operational table and stable URL.
            bindings['control_06']=prepare_case_navigation(client,batch.id)
        directories=directory_rows(catalog,bindings,snapshot,result,batch.id,
            support_rows=supports,formula_inputs=inputs)
        for key,rows in directories.items():working_rows(key,rows)
        for key in directories:
            existing=calc.prepare_fields(key)
            for spec in DIRECTORY_FIELDS:
                if spec['field_name'] not in existing:
                    calc.ensure_input_field(key,spec)
        sealed.update(directories)
        if isinstance(client,RollingShadowFeishu):
            for key in directories:
                plan_table(client,specs_by_key[key],sealed[key])
            # The shared partition directory is small, but its own route is
            # still prepared and checked instead of bypassing ownership.
            for key in navigation['sealed_tables']:
                plan_table(client,{'key':key,'name':'分表核对目录','base_key':'finance_results',
                                  'fields':DIRECTORY_FIELDS},sealed[key])
        month_keys={s['table_key'] for s in catalog['tables']+catalog['support_tables'] if s.get('dataset')=='months'}|{'calculation_04'}
        # API-created tables have an additional primary text field. Give it a
        # meaningful label/value, rather than exposing an empty first column.
        for key,rows in {**inputs,**sealed}.items():
            primary_names=set()
            from app.services.unified_finance_cost_tables import TABLES as COST_TABLES
            detail_columns=split_long_details(rows) if key in sealed or key in COST_TABLES else set()
            for physical in parts_for(client.state,key):
                fields=calc.physical_fields.get(physical)
                if fields is None:
                    fields=client.fields(physical);calc.physical_fields[physical]=fields
                for name in sorted(detail_columns):
                    found=fields.get(name)
                    if found and found['type']!=1:
                        raise ValueError('detail_continuation_field_type_changed:'+physical+':'+name)
                    if not found:
                        created=client.request('POST',client.table_path(physical)+'/fields',
                            json={'field_name':name,'type':1})['field']
                        if created.get('field_name')!=name or created.get('type')!=1 or not created.get('field_id'):
                            raise ValueError('detail_continuation_field_create_failed')
                        fields[name]=created
                primary=next((f for f in fields.values() if f.get('is_primary')),None)
                if primary and primary['type']==1:
                    name=primary['field_name']
                    desired_primary='期间' if key in month_keys else '名称'
                    if name in ('多行文本','名称') and name!=desired_primary and desired_primary not in fields:
                        renamed=client.request('PUT',client.table_path(physical)+'/fields/'+primary['field_id'],
                            json={'field_name':desired_primary,'type':1})['field']
                        if renamed.get('field_name')!=desired_primary or renamed.get('type')!=1:
                            raise ValueError('partition_primary_rename_failed:'+physical)
                        for row in rows:
                            if name in row:
                                value=row.pop(name)
                                if desired_primary in row and row[desired_primary]!=value:
                                    raise ValueError('partition_primary_value_conflict:'+physical)
                                row[desired_primary]=value
                        fields.pop(name)
                        fields[desired_primary]={**primary,**renamed}
                        name=desired_primary
                    primary_names.add(name)
            if len(primary_names)>1:
                raise ValueError('partition_primary_field_name_conflict:'+key)
            if primary_names:
                name=next(iter(primary_names))
                for row in rows:row.setdefault(name,str(row.get('内容/订单') or row.get('月份') or row['记录编号']))
            required={name for row in rows for name in row}
            for physical in parts_for(client.state,key):
                missing=required-set(calc.physical_fields[physical])
                if missing:
                    raise ValueError('finance_output_field_missing:'+physical+':'+','.join(sorted(missing)))
        contract={'formula_hash':digest(calc.formulas),'input_set_hash':digest(inputs),
                  'formula_set_hash':digest(expected),'sealed_set_hash':digest(sealed)}
        return {'calc':calc,'inputs':inputs,'expected':expected,'sealed':sealed,'contract':contract,
                'catalog':catalog,'specs_by_key':specs_by_key,
                'navigation_activation_plan':navigation['activation_plan'] if isinstance(client,RollingShadowFeishu) else [],
                'partition_bindings':navigation['bindings_override'] if isinstance(client,RollingShadowFeishu) else {}}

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
        if isinstance(client,RollingShadowFeishu):batch_id=client.record_batch_for(key,batch_id)
        expected={row['记录编号']:row for row in wanted};actual={}
        controlled_numbers={name for part in parts_for(client.state,key)
                            for name,f in client.fields(part).items() if f['type']==2}
        for record in read_union(client,key):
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
        if isinstance(client,RollingShadowFeishu):
            self.finalize_status({'batch_id':batch.id,'state':'syncing','cutoff':snapshot.get('as_of')},
                                 publish_binding=False)
        if isinstance(client,RollingShadowFeishu):
            client.input_columns={}
            for logical in plan["inputs"]:
                for physical in parts_for(client.state,logical):
                    fields=calc.physical_fields[physical]
                    names=frozenset(n for n,f in fields.items() if f["type"]!=20)
                    owned=client.state.get("rolling",{}).get(physical,{})
                    # Unknown or retired field ownership requires full records.
                    if (len(names)<len(fields) and not owned.get("pending") and
                            all(names.issuperset(r.get("names",())) for r in owned.get("rows",{}).values())):
                        client.input_columns[physical]=names
        with closing(append_sets(client,plan['inputs'])) as writes:
            for _ in writes:
                pass
        def read_set(values):
            def read(reader,key):
                stamp=client.record_batch_for(key,batch.id) if isinstance(client,RollingShadowFeishu) else batch.id
                return self._readback(reader,key,values[key],stamp)
            return dict(read_many(client,list(values),read))
        input_readback=read_set(plan['inputs'])
        if digest(input_readback)!=plan['contract']['input_set_hash']:
            raise ValueError('input_manifest_readback_mismatch')
        del input_readback
        verification=calc.verify(result,extra_expected=ext.expected_extension_values(calc,result),
            known_flags=getattr(ext,'KNOWN_FLAGS',{}))
        if verification['state']!='passed':
            return verification
        checked_fields=verification['checked_fields']
        del verification
        # Re-read formulas after calculation; edits cannot pass on stale metadata.
        for key in {s.split(':')[0] for s in calc.formulas}:
            current=client.fields(key)
            for identity,expression in calc.formulas.items():
                table,name=identity.split(':',1)
                if table==key and current.get(name,{}).get('property',{}).get('formula_expression')!=expression:
                    raise ValueError('formula_changed_during_calculation')
        bindings={}
        report_year=int(snapshot.get('year') or str((snapshot.get('months') or [snapshot['as_of']])[0])[:4])
        history=result.get('datasets',{}).get('historical_months',result.get('datasets',{}).get('months',[]))
        years=sorted({int(row['month'][:4]) for row in history})
        def current_view(key,visible,monthly=False,fields=None):
            visible_batch=client.record_batch_for(key,batch.id) if isinstance(client,RollingShadowFeishu) else batch.id
            fields=client.fields(key) if fields is None else fields
            metadata={'field_metadata':fields} if isinstance(client,RollingShadowFeishu) else {}
            if monthly and '期间' in fields:
                visible=set(visible)|{'期间'};visible.discard('月份')
            if not monthly or not isinstance(client,RollingShadowFeishu):
                return client.fixed_view(key,visible_batch,visible_fields=visible,**metadata)
            url=client.fixed_view(key,visible_batch,visible_fields=visible,year=report_year,**metadata)
            for value in years:
                client.fixed_view(key,visible_batch,visible_fields=visible,year=value,view_name=f'{value}年',**metadata)
            return url
        table_specs={s['table_key']:s for s in plan['catalog']['tables']+plan['catalog'].get('support_tables',[])}
        # Formula and operand tables also get a current-version view/binding.
        for key in plan['inputs']:
            physical_bindings=[]
            for physical in parts_for(client.state,key):
                fields=client.fields(physical)
                visible=({name for name,f in fields.items() if f['type']==2}
                    |calc.visible_formula_names(physical)|{'名称','内容/订单','月份','订单编号','分类'})
                if key=='calculation_02':
                    visible|={n for n in ('系统识别模式','人工指定模式','详情') if n in fields}
                if key=='foundation_19':
                    visible|={n for n in ('参数集','规则版本') if n in fields}
                if key=='calculation_12':
                    visible|={n for n in ('商品与规格','工厂单号','退货来源状态','系统默认状态','解析处置状态','关联接盘单号','操作填写说明','你的备注','详情') if n in fields}
                if key=='calculation_13':
                    visible|={n for n in ('参数集','详情') if n in fields}
                if key in HUMAN_VIEWS:
                    visible = current_finance_columns(calc, key, fields)
                if key == 'calculation_15':
                    desired={'月份','覆盖月数','收入','成本','利润','房租','固定费用'}
                    visible = {name for name in fields if name in {'月份'} or any(
                        name==calc.actual_formula_name(key,column) for column in desired if column!='月份')}
                if key == 'calculation_14':
                    visible = {name for name in fields if name in {'月份','业务日','入账日','订单编号','分类'} or any(
                        name==calc.actual_formula_name(key,column) for column in ('待清算','商家实扣','未归单返款'))}
                from app.services.unified_finance_cost_tables import TABLES as COST_TABLES, current_columns
                if key in COST_TABLES:
                    visible = current_columns(calc, key, fields)
                url=current_view(physical,visible,monthly=key=='calculation_04',fields=fields)
                table=client.state['tables'][physical]
                physical_bindings.append({'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True})
            bindings[key]={**physical_bindings[0],**plan.get('partition_bindings',{}).get(key,{})}
            if len(physical_bindings)>1:bindings[key]['parts']=physical_bindings
        with closing(append_sets(client,plan['sealed'])) as writes:
          for key in writes:
            spec=table_specs.get(key,plan.get('specs_by_key',{}).get(key,{'key':key}))
            physical_bindings=[]
            for physical in parts_for(client.state,key):
                fields=client.fields(physical)
                visible=set(display_plan(spec,fields)['visible_fields'])
                if '名称' in fields:
                    visible.add('名称');visible.discard('内容/订单')
                url=current_view(physical,visible,monthly=spec.get('dataset')=='months',fields=fields)
                table=client.state['tables'][physical]
                binding={'table_id':table['table_id'],'base_id':table['app_token'],'feishu_url':url,'verified':True}
                if isinstance(client,RollingShadowFeishu) and spec.get('allowed_note') and not spec.get('read_only'):
                    owned=client.state.get('rolling',{}).get(physical,{}).get('rows',{})
                    if any(r.get('retired') for r in owned.values()):
                        binding['retained_notes_url']=client.retained_notes_view(physical,visible_fields=visible,field_metadata=fields)
                physical_bindings.append(binding)
            bindings[key]={**physical_bindings[0],**plan.get('partition_bindings',{}).get(key,{})}
            if len(physical_bindings)>1:bindings[key]['parts']=physical_bindings
        # Writes already receive exact row acknowledgements. Read every sealed
        # result once, at the final barrier below, after all projections finish.
        # An earlier full scan would not replace this late-edit protection.
        # Result projections can take minutes. An editor may change an input or
        # an early result while later tabs are being written. Recheck the whole
        # input/formula/result contract at the end, before publishing any link.
        final_inputs=read_set(plan['inputs'])
        if digest(final_inputs)!=plan['contract']['input_set_hash']:
            raise ValueError('input_changed_during_projection')
        del final_inputs
        final_verification=calc.verify(result,extra_expected=ext.expected_extension_values(calc,result),
            known_flags=getattr(ext,'KNOWN_FLAGS',{}))
        if final_verification['state']!='passed':
            return final_verification
        self.returned_amounts = None
        if snapshot.get('normalized',{}).get('master_controls') is not None:
            from app.services.unified_finance_parameters import readback_amounts
            self.returned_amounts = readback_amounts(final_verification['observed'],result,calc.batch)
        del final_verification
        for key in {s.split(':')[0] for s in calc.formulas}:
            current=client.fields(key)
            for identity,expression in calc.formulas.items():
                table,name=identity.split(':',1)
                if table==key and current.get(name,{}).get('property',{}).get('formula_expression')!=expression:
                    raise ValueError('formula_changed_during_projection')
        final_sealed=read_set(plan['sealed'])
        if digest(final_sealed)!=plan['contract']['sealed_set_hash']:
            raise ValueError('result_changed_during_projection')
        del final_sealed
        if self.archive_root:
            verification_path=self.archive_root/'archives'/(str(batch.id)+'.verification.json')
            payload={**plan['contract'],'state':'passed','difference_count':0,
                     'checked_fields':checked_fields,'table_count':len(bindings)}
            if verification_path.exists() and json.loads(verification_path.read_text(encoding='utf-8'))!=payload:
                raise ValueError('immutable_readback_receipt_changed')
            temporary=verification_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload,ensure_ascii=False,sort_keys=True),encoding='utf-8')
            temporary.replace(verification_path)
        receipt={**plan['contract'],'state':'passed','difference_count':0,
                'source_hash':batch.source_manifest['fingerprint'],'result_set_hash':batch.result_hash,
                'checked_fields':checked_fields,'table_count':len(bindings),'mode':'shadow'}
        candidate={'batch_id':batch.id,'contract':plan['contract'],'verification':receipt,
                   'bindings':bindings,'activation_plan':plan.get('navigation_activation_plan',[])}
        candidate['sha256']=digest(candidate)
        # External verification precedes the pipeline's fresh source capture.
        # Keep the small candidate durable, but do not promote links yet.
        client.state['verified_navigation_candidate']=candidate
        client.checkpoint(client.state)
        # Finalizers need only the existing client. All full rows remain in the
        # immutable archive; retain no duplicate completed plan during capture.
        self._plans[batch.id]={'calc':calc,'navigation_candidate':candidate}
        return receipt

    def finalize_verified_navigation(self,receipt):
        """Promote only after the independent source/notes freshness check."""
        if receipt.get('state') not in ('published','verified_preview','financial_blocked'):
            return {'state':'not_eligible'}
        batch_id=receipt.get('batch_id')
        plan=self._plans.get(batch_id)
        client=plan['calc'].client if plan else self.client({},lambda value:None)
        candidate=client.state.get('verified_navigation_candidate')
        if not candidate or candidate.get('batch_id')!=batch_id:
            raise ValueError('verified_navigation_candidate_missing')
        if digest({k:v for k,v in candidate.items() if k!='sha256'})!=candidate.get('sha256'):
            raise ValueError('verified_navigation_candidate_changed')
        contract=candidate['contract'];verification=candidate['verification']
        if receipt.get('external_contract')!=contract:
            raise ValueError('verified_navigation_contract_mismatch')
        fresh=receipt.get('verification',{})
        for key in (*contract,'source_hash','result_set_hash','state','difference_count'):
            if fresh.get(key)!=verification.get(key):
                raise ValueError('verified_navigation_receipt_mismatch')
        if verification.get('state')!='passed' or verification.get('difference_count')!=0:
            raise ValueError('verified_navigation_not_verified')
        if self.archive_root:
            proof=client.state.get('archives',{}).get(str(batch_id))
            archive_path=self.archive_root/'archives'/(str(int(batch_id))+'.json.gz')
            if not proof or archive_digest(archive_path)!=proof.get('sha256'):
                raise ValueError('verified_navigation_archive_changed')
            path=self.archive_root/'archives'/(str(batch_id)+'.verification.json')
            saved=json.loads(path.read_text(encoding='utf-8'))
            expected={**contract,'state':'passed','difference_count':0,
                      'checked_fields':verification['checked_fields'],'table_count':verification['table_count']}
            if saved!=expected:
                raise ValueError('verified_navigation_archive_receipt_changed')
        if candidate['activation_plan']:
            from app.services.unified_finance_partition_directory import activate_partition_navigation
            activate_partition_navigation(client,candidate['activation_plan'])
        if self.binding_callback:
            self.binding_callback(candidate['bindings'])
        return {'state':'verified','batch_id':batch_id,'atomic_across_views':False}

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
        if isinstance(client,RollingShadowFeishu):
            spec=next(s for s in physical_specs(get_catalog()) if s['key']==key)
            plan_table(client,spec,values)
            if primary:
                for physical in parts_for(client.state,key)[1:]:
                    fields=client.fields(physical)
                    current=next((f for f in fields.values() if f.get('is_primary')),None)
                    if not current or current['type']!=1:
                        raise ValueError('partition_primary_field_type_conflict:'+physical)
                    if current['field_name']!=primary['field_name']:
                        if current['field_name'] not in ('多行文本','名称') or primary['field_name'] in fields:
                            raise ValueError('partition_primary_field_name_conflict:'+physical)
                        saved=client.request('PUT',client.table_path(physical)+'/fields/'+current['field_id'],
                            json={'field_name':primary['field_name'],'type':1})['field']
                        if saved.get('field_name')!=primary['field_name'] or saved.get('type')!=1:
                            raise ValueError('partition_primary_rename_failed:'+physical)
        append_logical(client,key,values);self._readback(client,key,values,batch_id)
        for physical in parts_for(client.state,key):
            client.fixed_view(physical,batch_id,visible_fields={'名称','内容/订单','日期','分类','处理结果'})
        table=client.state['tables'][key]
        binding={key:{'table_id':table['table_id'],'base_id':table['app_token'],
            'feishu_url':client.current_view_url(key) if isinstance(client,RollingShadowFeishu) else
                client.fixed_view(key,batch_id,visible_fields={'名称','内容/订单','日期','分类','处理结果'}),'verified':True}}
        if isinstance(client,RollingShadowFeishu):
            from app.services.unified_finance_partition_directory import (
                CASE_DIRECTORY_KEY,CASE_DIRECTORY_SPEC,prepare_case_navigation,case_navigation_rows,
            )
            binding[key]=prepare_case_navigation(client,batch_id)
            binding[key]['parts']=[{
                'table_id':client.state['tables'][part]['table_id'],
                'base_id':client.state['tables'][part]['app_token'],
                'feishu_url':client.current_view_url(part),'verified':True,
            } for part in parts_for(client.state,key)]
            counts={part:len(items) for part,items in split_rows(client,key,values).items()}
            navigation=case_navigation_rows(client,batch_id,parts_for(client.state,key),counts)
            plan_table(client,CASE_DIRECTORY_SPEC,navigation)
            append_logical(client,CASE_DIRECTORY_KEY,navigation)
            self._readback(client,CASE_DIRECTORY_KEY,navigation,batch_id)
            from app.services.unified_finance_partition_directory import activate_partition_navigation, case_activation_plan
            activate_partition_navigation(client,case_activation_plan(client,batch_id))
        if self.binding_callback:self.binding_callback(binding)
        return binding[key]

    def finalize_status(self,receipt,*,publish_binding=True):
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
                'syncing':'正在同步候选数据，尚未通过本批核验；此前已验版本请在ERP历史批次查看',
                'financial_blocked':'飞书公式复核通过；具体未核项目保留在异常表',
                'verified_preview':'本批复核通过，保留为预览',
                'stale_source':'资料或备注中途变化，本批未发布',
                'stale_formula':'计算版本中途变化，本批未发布',
                'verification_failed':'本批有明确差异，未发布',
                'failed':'本批运行失败；飞书当前表可能仍有候选数据，此前已验版本保留在ERP历史批次'}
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
        if publish_binding and self.binding_callback:self.binding_callback(binding)
        return binding[key]
