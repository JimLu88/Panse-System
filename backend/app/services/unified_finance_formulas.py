"""Feishu computes from original operands; Python independently checks each cent."""
from __future__ import annotations

import json
import time
from decimal import Decimal, InvalidOperation

from app.services.unified_finance_feishu import field, scalar, number, digest
from app.services.unified_finance_schema import SPECIAL

from app.services.unified_finance_calculation_center import VERSION as FORMULA_VERSION
UNKNOWN='待核金额'
SUMMARY_BASIS_FIELDS={
    '原收入依据已知':'gross_cents','退款依据已知':'refund_cents','收入依据已知':'revenue_cents',
    '成本依据已知':'cost_cents','订单成本依据已知':'order_cost_cents','期间费用依据已知':'period_cost_cents',
    '实账依据已知':'confirmed_cents','预留依据已知':'estimated_cents','房租依据已知':'rent_cents',
}
MAIN_KNOWN_FLAGS={
    "foundation_04":{"按成本暂计分":"暂计金额已知","经营收入分":"经营金额已知"},
    'calculation_01':{'预估分':'预估已知','实际分':'实际依据已知','核算分':'金额已知','保守预留分':'金额已知'},
    **{key:{'原收入分':'原收入依据已知','退款分':'退款依据已知','收入分':'收入已知',
             '订单成本分':'订单成本依据已知','期间费用分':'期间费用依据已知','成本分':'成本已知',
             '利润分':'利润已知','实账分':'实账依据已知','保守预留分':'预留依据已知','房租分':'房租依据已知',
             **({'最保守利润分':'利润已知','常规核算利润分':'利润已知'}
                if key in ('calculation_03','calculation_04') else {})}
       for key in ('calculation_02','calculation_03','calculation_04')},
}


from app.services.unified_finance_calculation_center import SUMMARY_DISPLAY

class FormulaCalculation:
    def __init__(self,client,batch_id,*,prepared_fields=None,table_parts=None,
                 formula_generation=None,formula_budget=None):
        self.client=client;self.batch=str(batch_id)
        # This map belongs to one preparation only. The client itself remains
        # uncached, so execute and final verification always reread live fields.
        self.topology=None
        if table_parts is not None and (formula_generation is not None or any(len(parts)>1 for parts in table_parts.values())):
            from app.services.unified_finance_formula_topology import FormulaTopology
            self.topology=FormulaTopology(table_parts,formula_generation,budget=formula_budget)
        self.physical_fields=prepared_fields if prepared_fields is not None else {}
        self.fields={} if self.topology else self.physical_fields
        self._formula_names={}
        self.formulas={}

    def prepare_fields(self,key):
        if self.topology:
            parts=self.topology.physical_keys(key)
            for physical in parts:
                if physical not in self.physical_fields:
                    self.physical_fields[physical]=self.client.fields(physical)
            common=set(self.physical_fields[parts[0]])
            for physical in parts[1:]:
                common.intersection_update(self.physical_fields[physical])
            view=self.fields.setdefault(key,{})
            view.clear()
            for name in common:
                first=self.physical_fields[parts[0]][name]
                if any(self.physical_fields[physical][name]['type']!=first['type'] for physical in parts):
                    raise ValueError('shard_field_type_changed:'+key+':'+name)
                view[name]=first
            for logical,actual in self._formula_names.get(key,{}).items():
                if all(actual in self.physical_fields[physical] for physical in parts):
                    view[logical]=self.physical_fields[parts[0]][actual]
            return view
        if key not in self.fields:
            self.fields[key]=self.client.fields(key)
        return self.fields[key]

    def ensure_input_field(self,key,spec):
        if self.topology:
            self.prepare_fields(key)
            name=spec['field_name'];parts=self.topology.physical_keys(key)
            # Check every target before creating the first field. External or
            # old-generation fields count against the real metadata budget.
            for physical in parts:
                fields=self.physical_fields[physical]
                found=fields.get(name)
                if found and found['type']!=spec['type']:
                    raise ValueError('field_type_changed:'+physical+':'+name)
                self.topology.budget.field(physical,fields,name)
            for physical in parts:
                fields=self.physical_fields[physical]
                if name in fields:
                    continue
                try:
                    created=self.client.request('POST',self.client.table_path(physical)+'/fields',json=spec)['field']
                    if (created.get('field_name')!=name or created.get('type')!=spec['type']
                            or not created.get('field_id')):
                        raise ValueError('owned_field_create_readback_failed')
                except Exception:
                    self.physical_fields.pop(physical,None)
                    self.fields.pop(key,None)
                    raise
                fields[name]=created
            return self.prepare_fields(key)[name]
        current=self.prepare_fields(key)
        found=current.get(spec['field_name'])
        if found:
            if found['type']!=spec['type']:
                raise ValueError('field_type_changed:'+spec['field_name'])
            return found
        try:
            created=self.client.request('POST',self.client.table_path(key)+'/fields',json=spec)['field']
            if (created.get('field_name')!=spec['field_name'] or created.get('type')!=spec['type']
                    or not created.get('field_id')):
                raise ValueError('owned_field_create_readback_failed')
        except Exception:
            # A failed/unknown create must be read back before any next attempt.
            self.fields.pop(key,None)
            raise
        current[spec['field_name']]=created
        return created

    def initialize(self):
        for key in ['foundation_04','foundation_06','foundation_12','foundation_13','foundation_19','calculation_01','calculation_02','calculation_03','calculation_04','calculation_12','calculation_13']:
            fields=self.prepare_fields(key)
            for spec in SPECIAL[key]:
                if spec['field_name'] not in fields:
                    self.ensure_input_field(key,spec)
            extras = ['实际依据已知','逐项核定','核定总额分','另项已含分'] if key=='calculation_01' else list(SUMMARY_BASIS_FIELDS) if key in ('calculation_02','calculation_03','calculation_04') else []
            if key=="foundation_04":
                extras += ["经营金额已知","暂计金额已知","小红书标识","下单日整数","实收已知"]
            if key=="foundation_06":
                extras += ["收入暂缓"]
            for name in extras:
                if name not in fields:
                    self.ensure_input_field(key,field(name,2,formatter='0'))

    def ref(self,key,name,current=False):
        if self.topology:
            return self.topology.ref(key,name,current)
        fid=self.fields[key][name]['field_id']
        return f'CurrentValue.$field[{fid}]' if current else f'bitable::$table[{self.client.state["tables"][key]["table_id"]}].$field[{fid}]'

    def formula(self,key,name,expression):
        if self.topology:
            self.prepare_fields(key)
            actual_name=self.topology.field_name(name)
            # Fork only the affected dependency chain. Rebuilding all 92 order
            # columns would exceed the physical field budget on an existing Base.
            if ((key=="foundation_04" and name=="经营收入分") or
                    (key in ("calculation_02","calculation_03","calculation_04","calculation_15")
                     and name in {"异常核查提示","规则核算商品分","原收入分","收入分","利润分","最保守利润分","常规核算利润分","净销售额","净利润","收入","利润","固定费用合计"})):
                actual_name=name+"__g"+digest(["parity-v1",self.topology.generation])[:12]
            if key in ("calculation_16", "calculation_17", "calculation_19"):
                actual_name=name+"__g"+digest(["statement-balance-v2-transfer-cell",self.topology.generation])[:12]
            if key=='foundation_25' or (key=='calculation_10' and name in ('待核销分','待核销','风险上限分','风险上限')):
                actual_name=name+"__g"+digest(["clearing-ledger-v2-wallet-refunds",self.topology.generation])[:12]
            compiled={}
            def table_id(referenced):
                value=self.client.state['tables'][referenced]
                # Every formula-connected shard must remain in one Base.
                destination_base=self.client.state['tables'][physical].get('app_token')
                if destination_base and value.get('app_token')!=destination_base:
                    raise ValueError('formula_cross_base_reference:'+referenced)
                return value['table_id']
            def field_id(logical,physical,column):
                self.prepare_fields(logical)
                actual=self._formula_names.get(logical,{}).get(column,column)
                found=self.physical_fields[physical].get(actual)
                if not found or not found.get('field_id'):
                    raise ValueError('formula_dependency_field_missing:'+physical+':'+actual)
                if found['type']==20 and column not in self._formula_names.get(logical,{}):
                    raise ValueError('formula_generation_dependency_not_installed:'+logical+':'+column)
                return found['field_id']
            for physical in self.topology.physical_keys(key):
                self.topology.budget.field(physical,self.physical_fields[physical],actual_name)
                value=self.topology.compile(expression,key,physical,table_id=table_id,field_id=field_id)
                self.topology.budget.expression(physical,actual_name,value)
                compiled[physical]=value
            for physical,value in compiled.items():
                fields=self.physical_fields[physical]
                found=fields.get(actual_name)
                try:
                    if found:
                        if found['type']!=20 or found.get('property',{}).get('formula_expression')!=value:
                            previous=found.get('property',{}).get('formula_expression')
                            approved=self.client.state.get('formula_upgrade_from',{}).get(physical+':'+actual_name)
                            if (found['type']!=20 or not approved or digest(previous)!=approved
                                    or self.client.state.get('published_batches')):
                                raise ValueError('formula_changed:'+actual_name)
                            found=self.client.request('PUT',self.client.table_path(physical)+'/fields/'+found['field_id'],
                                json=field(actual_name,20,formula_expression=value))['field']
                    else:
                        found=self.client.request('POST',self.client.table_path(physical)+'/fields',
                            json=field(actual_name,20,formula_expression=value))['field']
                    if (found.get('field_name')!=actual_name or found.get('type')!=20 or not found.get('field_id')
                            or found.get('property',{}).get('formula_expression')!=value):
                        raise ValueError('owned_formula_create_readback_failed:'+physical+':'+actual_name)
                except Exception:
                    # An unknown POST can have created the column. Never retry
                    # creation with stale metadata on this preparation object.
                    self.physical_fields.pop(physical,None)
                    self.fields.pop(key,None)
                    raise
                fields[actual_name]=found
                self.formulas[physical+':'+actual_name]=value
            self._formula_names.setdefault(key,{})[name]=actual_name
            self.prepare_fields(key)
            return self.ref(key,name)
        f=self.fields[key].get(name)
        if f:
            if f['type']!=20 or f.get('property',{}).get('formula_expression')!=expression:
                previous=f.get('property',{}).get('formula_expression')
                approved=self.client.state.get('formula_upgrade_from',{}).get(key+':'+name)
                if f['type']!=20 or not approved or digest(previous)!=approved or self.client.state.get('published_batches'):
                    raise ValueError('formula_changed:'+name)
                f=self.client.request('PUT',self.client.table_path(key)+'/fields/'+f['field_id'],
                    json=field(name,20,formula_expression=expression))['field']
        else:
            f=self.client.request('POST',self.client.table_path(key)+'/fields',json=field(name,20,formula_expression=expression))['field']
        self.fields[key][name]=f;self.formulas[key+':'+name]=expression
        return self.ref(key,name)

    def filtered(self,source,column,dest,matches,*,extra=None,function='SUM'):
        if self.topology:
            return self.topology.filtered(source,column,dest,matches,extra=extra,function=function)
        conditions=[f'{self.ref(source,a,True)}={self.ref(dest,b)}' for a,b in matches]
        if extra:
            conditions.extend(extra)
        condition=conditions[0] if len(conditions)==1 else 'AND('+','.join(conditions)+')'
        table=self.client.state['tables'][source]['table_id']
        return f'{function}(bitable::$table[{table}].FILTER({condition}).$field[{self.fields[source][column]["field_id"]}])'

    def install(self):
        self.initialize();key='calculation_01';r=lambda name:self.ref(key,name)
        total_expr=f'MAX({r("原预估分")},{r("保守分")})'
        known_expr=r('有预估')
        if '使用产品公式' in self.fields[key]:
            from app.services.unified_finance_price_formulas import price_estimate_expression,price_estimate_known_expression
            total_expr=f'IF({r("使用产品公式")}=1,MAX({price_estimate_expression(self)},{r("保守分")}),{total_expr})'
            known_expr=f'IF({r("使用产品公式")}=1,{price_estimate_known_expression(self)},{known_expr})'
        if '预算预留' in self.fields[key]:
            from app.services.unified_finance_formula_extensions import budget_estimate_expression
            total_expr=f'IF({r("预算预留")}=1,{budget_estimate_expression(self)},{total_expr})'
        total_expr=f'IF({r("逐项核定")}=1,{r("核定总额分")}-{r("另项已含分")},{total_expr})'
        total=self.formula(key,'总依据分',total_expr)
        estimate_known=self.formula(key,'预估已知',f'IF({known_expr}=1,1,0)')
        estimate=(f'IF({r("固定分摊")}=1,INT({r("分子")}/{r("分母")})+IF({r("末月")}=1,MOD({r("分子")},{r("分母")}),0),'
            f'INT({total}/{r("总数量")})*{r("数量")}+MAX(0,MIN({r("开始")}+{r("数量")},MOD({total},{r("总数量")}))-MIN({r("开始")},MOD({total},{r("总数量")}))))')
        est=self.formula(key,'预估分',f'IF({estimate_known}=1,{estimate},0)')
        actual_column='核算实际分' if '核算实际分' in self.fields['foundation_13'] else '实际分'
        actual=self.formula(key,'实际分',self.filtered('foundation_13',actual_column,key,[('批次','批次'),('覆盖编号','记录编号')]))
        known=self.formula(key,'金额已知',f'IF(OR({r("完结")}=1,{estimate_known}=1),1,0)')
        cost=self.formula(key,'核算分',f'IF({r("完结")}=1,{actual},IF({known}=1,MAX({est},{actual}),0))')
        self.formula(key,'保守预留分',f'MAX(0,{cost}-{actual})')
        fact = "foundation_04"
        p = lambda col:self.filtered("foundation_19",col,fact,[("批次","批次")])
        day = self.ref(fact,"下单日整数")
        block = self.formula(fact,"暂缓标识",
            f'IF(AND({self.ref(fact,"小红书标识")}=1,{p("小红书收入计入利润")}=0,{day}>={p("小红书生效日")},{day}<={p("小红书截止日")}),1,0)')
        own = [("批次","批次"),("订单编号","订单编号")]
        parity = self.formula(fact,"按成本暂计分",
            f'IF(AND({block}=1,{p("小红书暂停实收时按成本暂计")}=1),'
            + self.filtered("calculation_01","核算分",fact,own) + ',0)')
        self.formula(fact,"经营收入分", f'IF({block}=1,{parity},{self.ref(fact,"原收入分")})')
        self.formula("foundation_06","经营退款分",f'IF({self.ref("foundation_06","收入暂缓")}=1,0,{self.ref("foundation_06","退款分")})')
        # All summary pages ultimately derive from these same monthly rows.
        for dest in ['calculation_02','calculation_03','calculation_04']:
            matches=[('批次','批次'),('订单编号','订单编号')] if dest=='calculation_02' else [('批次','批次'),('月份','月份')]
            revenue=self.formula(dest,'原收入分',self.filtered('foundation_04','经营收入分',dest,matches))
            refunds=self.formula(dest,'退款分',self.filtered('foundation_06','经营退款分',dest,matches))
            net=self.formula(dest,'收入分',f'{revenue}-{refunds}')
            income_known=self.formula(dest,'收入已知',f'IF({self.ref(dest,"收入依据已知")}=1,1,0)')
            all_known=self.filtered(key,'金额已知',dest,matches)
            all_count=self.filtered(key,'记录编号',dest,matches,function='COUNTA')
            cost_known=self.formula(dest,'成本已知',f'IF(AND({self.ref(dest,"成本依据已知")}=1,{all_known}={all_count}),1,0)')
            self.formula(dest,'利润已知',f'IF(AND({income_known}=1,{cost_known}=1),1,0)')
            order_extra=[f'NOT({self.ref(key,"订单编号",True)}="")']
            period_extra=[f'{self.ref(key,"订单编号",True)}=""']
            oc=self.filtered(key,'核算分',dest,matches,extra=order_extra)
            pc=self.filtered(key,'核算分',dest,matches,extra=period_extra)
            order=self.formula(dest,'订单成本分',oc)
            period=self.formula(dest,'期间费用分',pc)
            total=self.formula(dest,'成本分',f'{oc}+{pc}')
            self.formula(dest,'利润分',f'{net}-{total}')
            self.formula(dest,'实账分',self.filtered(key,'实际分',dest,matches))
            self.formula(dest,'保守预留分',self.filtered(key,'保守预留分',dest,matches))
            rent=f'OR({self.ref(key,"分类",True)}="rent",AND({self.ref(key,"固定分摊",True)}=1,CONTAINTEXT({self.ref(key,"分类",True)},"房租")))'
            self.formula(dest,'房租分',self.filtered(key,'核算分',dest,matches,extra=[rent]))
            if dest in ('calculation_03','calculation_04'):
                is_fixed=f'OR({self.ref(key,"分类",True)}="rent",{self.ref(key,"固定分摊",True)}=1)'
                # A missing order cost must not hide known fixed charges.
                fixed_known=self.filtered(key,'金额已知',dest,matches,extra=[is_fixed])
                fixed_count=self.filtered(key,'记录编号',dest,matches,extra=[is_fixed],function='COUNTA')
                self.formula(dest,'固定费用分',self.filtered(key,'核算分',dest,matches,extra=[is_fixed]))
                unrem=self.formula(dest,'未备注待核支出分',self.filtered(
                    key,'核算分',dest,matches,extra=[period_extra[0],f'{self.ref(key,"分类",True)}="待核杂费"']))
                cons=self.formula(dest,'最保守利润分',f'{net}-{total}')
                self.formula(dest,'常规核算利润分',f'{cons}+{unrem}')

            if dest in ('calculation_03','calculation_04'):
                for label, column in SUMMARY_DISPLAY.items():
                    known = (f'{fixed_known}={fixed_count}' if column == '固定费用分'
                             else f'{self.ref(dest,MAIN_KNOWN_FLAGS[dest][column])}=1')
                    self.formula(dest, label, f'IF({known},{self.ref(dest,column)}/100,"待核金额")')

    def base_row(self,row):
        ident=str(row['id'])
        return {'内容/订单':str(row.get('order_no') or row.get('order_id') or row.get('month') or ident),
                '记录编号':self.batch+':'+ident,'批次':self.batch,'月份':str(row.get('month') or ''),
                '订单编号':str(row.get('order_id') or ''),'组件编号':str(row.get('component_id') or ''),
                '分类':str(row.get('category') or '')}

    def write_inputs(self,result,*,write=True):
        inputs=result['formula_inputs'];receipt={};orders=[];refunds=[];actuals=[];allocations=[];spans=[]
        booked={r["id"]:r for r in result["datasets"]["orders"]}
        withheld = set()
        for item in inputs.get('orders',[]):
            if item.get("income_deferred"):
                withheld.add(item["id"])
            row=self.base_row({**item,'order_id':item['id']});row['原收入分']=item['gross_cents']
            selected=booked.get(item["id"],{})
            row.update({"经营金额已知":int(selected.get("gross_cents") is not None),
                        "暂计金额已知":int(selected.get("provisional_income_cents",0) is not None)})
            row.update({"小红书标识":int(item.get("platform")=="小红书"),"实收已知":int(item.get("gross_cents") is not None),
                        "下单日整数":int(str(item.get("order_date") or "")[:10].replace("-","") or 0)})
            orders.append(row)
        for item in inputs.get('refunds',[]):
            row=self.base_row(item);row['退款分']=item['amount_cents'];row['收入暂缓']=int(item.get('order_id') in withheld);refunds.append(row)
        for item in inputs.get('allocations',[]):
            row=self.base_row(item);row['付款分']=item['amount_cents'];allocations.append(row)
        for item in result['formula_rows']:
            # Missing operands remain explicitly unknown; zero is only a gated placeholder.
            row=self.base_row(item)
            row.update({'开始':item['start'],'数量':item['quantity'],'总数量':item['estimate_quantity'],
                '原预估分':item.get('source_estimate_cents') or 0,'保守分':item.get('source_conservative_cents') or 0,
                '分子':item.get('estimate_numerator') or 0,'分母':item.get('estimate_denominator') or 1,
                '固定分摊':int(bool(item.get('fixed_source_id'))),'末月':int(bool(item.get('estimate_is_last'))),
                '完结':int(item['final']),'有预估':int(item['estimate_cents'] is not None),
                '实际依据已知':int(item['actual_cents'] is not None)})
            # Fixed and legacy exact source values still enter as original operands.
            if item.get('source_estimate_cents') is None and item.get('source_conservative_cents') is None and item.get('estimate_total_cents') is not None:
                row['原预估分']=item['estimate_total_cents']
            if item.get('price_formula_applies') and item.get('category') in ('platform','tax'):
                # The guard must not mask a lower Feishu result with the same
                # Python estimate. Only the genuine fallback actual is a floor.
                actual_floor = item.get('source_conservative_cents')
                if actual_floor == item.get('source_estimate_cents'):
                    row['保守分'] = 0
            review=item.get('cost_review') or {}
            row.update({'逐项核定':int(bool(review)), '核定总额分':review.get('target_cents',0),
                        '另项已含分':review.get('included_cents',0)})
            if review:
                row.update({'原预估分':review.get('original_estimate_cents') or 0,
                            '保守分':review.get('original_conservative_cents') or 0})
            spans.append(row)
            if item.get('installation_original'):
                original = item['installation_original']
                gross, discount = original['gross_cents'], original['random_discount_cents']
                if (item['category'] != 'install' or not item['final'] or len(item['actual_ids']) != 1
                        or item.get('fee_operands') or item.get('card_refund')
                        or any(type(x) is not int for x in (gross, discount, original['cash_cents']))
                        or not 0 <= discount < gross or gross - discount != original['cash_cents']
                        or item['actual_amounts_cents'] != [original['cash_cents']]):
                    raise ValueError('installation_original_scope_invalid')
                for suffix, signed, label in (('service', gross, '安装费'), ('discount', -discount, '随机立减')):
                    if signed:
                        a = self.base_row({**item, 'id':item['actual_ids'][0]+':'+suffix})
                        a.update({'覆盖编号':self.batch+':'+item['id'], '实际分':signed,
                                  '内容/订单':f"万师傅第{original['line']}行 {label}"})
                        actuals.append(a)
                continue
            if item.get("fee_operands"):
                lines = item["fee_operands"]
                if (item["category"] != "platform" or item["actual_ids"] != ["settlement-fee:"+item["order_id"]]
                        or len({k for k,v in lines}) != len(lines)
                        or not all(k.startswith("order_settlements:") and type(v) is int for k,v in lines)
                        or item["actual_amounts_cents"] != [sum(v for k,v in lines)]):
                    raise ValueError("历史全资券费用分录不一致")
                for key, signed in lines:
                    a = self.base_row({**item, "id":"platform-line:"+key})
                    a.update({"覆盖编号":self.batch+":"+item["id"], "实际分":signed,
                              "内容/订单":"平台结算 "+key.split(":")[-1]})
                    actuals.append(a)
                continue
            credit = item.get('card_refund')
            if credit:
                # Two statement operands. Feishu sums these signed lines by coverage.
                gross, refund = credit['gross_cents'], credit['returned_cents']
                if (len(item['actual_ids']) != 1 or not 0 < refund <= gross
                        or item['actual_amounts_cents'] != [gross - refund]
                        or item['component_id'] != f"promotion:{credit['payment_id']}"):
                    raise ValueError('promotion_refund_scope_invalid')
                for ref, signed, title in ((credit['payment_id'], gross, '金卡原付款'),
                                            (credit['refund_id'], -refund, '金卡退回余额')):
                    a = self.base_row({**item, 'id':f'promotion:{ref}:actual'})
                    a.update({'覆盖编号':self.batch+':'+item['id'], '实际分':signed,
                              '内容/订单':f'{title} #{ref}'})
                    actuals.append(a)
                continue
            for ident,amount in zip(item['actual_ids'],item['actual_amounts_cents']):
                a=self.base_row({**item,'id':ident});a['覆盖编号']=self.batch+':'+item['id'];a['实际分']=amount;actuals.append(a)
        if '核算实际分' in self.fields.get('foundation_13',{}):
            from app.services.unified_finance_inventory_bridge import bind_inventory_actuals
            bind_inventory_actuals(self,result,actuals)
        for key,rows in [('foundation_04',orders),('foundation_06',refunds),('foundation_12',allocations),('foundation_13',actuals),('calculation_01',spans)]:
            receipt[key]={'rows':len(rows),'hash':digest(rows),'records':rows}
            if write:
                self.client.append_records(key,rows)
        monthly = result['datasets'].get('historical_months', result['datasets']['months'])
        for key,items in [('calculation_02',result['datasets']['orders']),('calculation_03',monthly),('calculation_04',monthly)]:
            rows=[]
            for item in items:
                row=self.base_row({**item,**({'order_id':item['id']} if key=='calculation_02' else {})})
                row.update({name:int(item.get(source) is not None) for name,source in SUMMARY_BASIS_FIELDS.items()})
                if key=='calculation_02':
                    row['订单成本依据已知']=int(item.get('cost_cents') is not None)
                    row['期间费用依据已知']=1
                rows.append(row)
            if write:
                self.client.append_records(key,rows)
            receipt[key]={'rows':len(rows),'hash':digest(rows),'records':rows}
        return receipt

    def expected_values(self,result):
        expected={'calculation_01':{self.batch+':'+r['id']:{'预估分':r['estimate_cents'],'实际分':r['actual_cents'],'核算分':r['cost_cents'],
            '保守预留分':None if r['cost_cents'] is None else r['cost_cents']-r['actual_cents']} for r in result['formula_rows']}}
        mapping={'原收入分':'gross_cents','退款分':'refund_cents','收入分':'revenue_cents','订单成本分':'order_cost_cents','期间费用分':'period_cost_cents',
                 '成本分':'cost_cents','利润分':'profit_cents','房租分':'rent_cents','实账分':'confirmed_cents','保守预留分':'estimated_cents'}
        month_mapping={**mapping,'固定费用分':'fixed_cost_cents','未备注待核支出分':'unremarked_reserve_cents',
                       '最保守利润分':'conservative_profit_cents','常规核算利润分':'aligned_profit_cents'}
        monthly = result['datasets'].get('historical_months', result['datasets']['months'])
        expected['calculation_04']={self.batch+':'+r['id']:{name:r.get(key) for name,key in month_mapping.items()} for r in monthly}
        for values in expected['calculation_04'].values():
            values.update({label:values[column] for label,column in SUMMARY_DISPLAY.items()})
        expected['calculation_03']=expected['calculation_04']
        expected['calculation_02']={self.batch+':'+r['id']:{name:r[key] for name,key in mapping.items() if key not in ('order_cost_cents','period_cost_cents')} for r in result['datasets']['orders']}
        expected["foundation_04"]={self.batch+':'+r['id']:{"按成本暂计分":r.get("provisional_income_cents",0),
            "经营收入分":r.get("gross_cents")} for r in result['datasets']['orders']}
        return expected

    def records(self,key,reader=None):
        """Read each physical shard once; never substitute an older formula field."""
        reader=reader or self.client
        if not self.topology:
            yield from reader.records(key)
            return
        aliases=self._formula_names.get(key,{})
        for physical in self.topology.physical_keys(key):
            from app.services.unified_finance_feishu import ShadowFeishu
            if (getattr(reader.records,"__func__",None) is ShadowFeishu.records and
                    physical in reader.input_columns):
                columns=reader.input_columns[physical].union(aliases.values())
                records=reader.records(physical,columns=columns)
            else:
                records=reader.records(physical)
            for record in records:
                fields=dict(record['fields'])
                for logical,actual in aliases.items():
                    fields.pop(logical,None)
                    if actual in record['fields']:
                        fields[logical]=record['fields'][actual]
                yield {**record,'fields':fields}

    def actual_formula_name(self,key,name):
        """Logical amount/known flag -> this preparation's physical column."""
        return self._formula_names.get(key,{}).get(name,name)

    def visible_formula_names(self,physical):
        """Only the installed generation; callers hide other type-20 fields."""
        prefix=physical+':'
        return {identity[len(prefix):] for identity in self.formulas if identity.startswith(prefix)}

    def formula_aliases(self,key):
        if self.topology:
            return dict(self._formula_names.get(key,{}))
        return {name:name for name in self.visible_formula_names(key)}

    def verify(self,result,*,attempts=8,wait_seconds=2,extra_expected=None,known_flags=None):
        from app.services.unified_finance_feishu import read_many
        expected=self.expected_values(result)
        for table_key,table_rows in (extra_expected or {}).items():
            target=expected.setdefault(table_key,{})
            for rec_id,fields_map in table_rows.items():
                target.setdefault(rec_id,{}).update(fields_map)
        last=[];observed={}
        for attempt in range(attempts):
            last=[];observed={}
            for table,records in read_many(self.client,list(expected),lambda reader,key:list(self.records(key,reader))):
                rows=expected[table]
                found={}
                for record in records:
                    f=record['fields']
                    if scalar(f.get('批次'))!=self.batch:
                        continue
                    ident=scalar(f.get('记录编号'))
                    if ident in found:
                        last.append({'table':table,'id':ident,'code':'duplicate'})
                    found[ident]=f
                if set(found)!=set(rows):
                    last.append({'table':table,'code':'row_set','missing':sorted(set(rows)-set(found)),'extra':sorted(set(found)-set(rows))})
                observed[table]={}
                for ident,wanted in rows.items():
                    actual=found.get(ident,{})
                    observed[table][ident]={}
                    for name,value in wanted.items():
                        got=scalar(actual.get(name))
                        try:
                            from app.services.unified_finance_calculation_center import FIELD_SCALES
                            scale=FIELD_SCALES.get(table,{}).get(name,1)
                            got=None if got==UNKNOWN else number(Decimal(str(got))*scale) if scale!=1 else number(got)
                            flag=(known_flags or {}).get(table,{}).get(name) or MAIN_KNOWN_FLAGS.get(table,{}).get(name)
                            # The fixed-only formula checks completeness without an extra
                            # physical column per generation. Never use total order readiness.
                            if (table in ('calculation_03','calculation_04') and name=='固定费用分'
                                    and scalar(actual.get('固定费用合计'))==UNKNOWN):
                                got=None
                            if flag and number(actual.get(flag))==0:
                                got=None
                        except (ValueError,TypeError,InvalidOperation):
                            got='not_ready_or_invalid:'+str(got)[:120]
                        if got!=value:
                            last.append({'table':table,'id':ident,'field':name,'expected':value,'observed':got})
                        observed[table][ident][name]=got
            if not last:
                return {'state':'passed','difference_count':0,'formula_hash':digest(self.formulas),
                    'formula_set_hash':digest(observed),'checked_fields':sum(len(v) for rows in expected.values() for v in rows.values()),'observed':observed}
            if attempt+1<attempts:
                time.sleep(wait_seconds)
        return {'state':'failed','difference_count':len(last),'differences':last[:100],
                'formula_hash':digest(self.formulas),'formula_set_hash':digest(observed)}
