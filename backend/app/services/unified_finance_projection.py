"""Readable projections of one batch. No new accounting algorithms."""
from __future__ import annotations

import json
from decimal import Decimal

CATEGORIES={'wood':'货款','parts':'配件材料','packing':'打包','logistics':'物流','installation':'安装',
    'platform_fee':'平台费用','tax':'税费','rent':'房租','salary':'人工费用','ai_software':'AI与软件',
    'marketing':'营销推广','sample_development':'样品开发','aftersales':'售后','unclassified':'待核归属'}


def rows_for(spec,snapshot,result):
    dataset=spec.get('dataset')
    if not dataset:
        return []
    if dataset.startswith('source__'):
        source=snapshot.get('source_datasets',{}).get(dataset,{})
        return source.get('rows',[]) if isinstance(source,dict) else source
    datasets=result.get('datasets',{})
    rows=datasets.get('historical_months',datasets.get('months',[])) if dataset=='months' else datasets.get(dataset,[])
    filters=spec.get('row_filters',{})
    return [r for r in rows if all(r.get(k) in v if isinstance(v,list) else r.get(k)==v for k,v in filters.items())]


def amount(row,*keys):
    for key in keys:
        if key in row:
            value=row[key]
            return float(Decimal(value)/100) if type(value) is int else None
    return None


def project(spec,snapshot,result,batch_id):
    dataset=spec.get('dataset');source_only=bool(dataset and dataset.startswith('source__'))
    rows=rows_for(spec,snapshot,result);outputs=[]
    for index,row in enumerate(rows):
        ident=str(row.get('id',row.get('month',index)))
        output={'记录编号':f'{batch_id}:{dataset}:{ident}','批次':str(batch_id),'你的备注':'',
                '详情':json.dumps(row,ensure_ascii=False,sort_keys=True,allow_nan=False)}
        if dataset=='months':
            output['月份']=str(row['month'])
            for name,key in [('收入','revenue_cents'),('订单成本','order_cost_cents'),('期间费用','period_cost_cents'),
                             ('房租','fixed_cost_cents'),('常规核算利润','aligned_profit_cents'),
                             ('未备注待核支出','unremarked_reserve_cents'),('最保守利润','conservative_profit_cents'),
                             ('利润','profit_cents')]:
                value=amount(row,'rent_cents','fixed_cost_cents') if name=='房租' else amount(row,key)
                if value is not None:
                    output[name]=value
            if type(row.get('anomaly_count')) is int:
                output['待核异常笔数']=row['anomaly_count']
        else:
            category=str(row.get('category') or '')
            output.update({'内容/订单':str(row.get('title') or row.get('item') or row.get('name') or row.get('order_no') or row.get('order_id') or row.get('message') or ident),
                '日期':str(row.get('date') or row.get('month') or row.get('as_of') or ''),
                '分类':CATEGORIES.get(category,category),'来源编号':ident,
                '处理结果':'原始资料，未作利润核算' if source_only else str(row.get('treatment') or row.get('status') or ('已按凭证确认' if row.get('all_confirmed') else '并行试算，可展开核对'))})
            if row.get('action'):
                output['处理结果']=str(row['action'])
            value=amount(row,'amount_cents','cost_cents','remaining_cash_cents','balance_cents','outstanding_cents','gross_cents')
            if value is not None:
                output['金额']=value
            elif any(k.endswith('_cents') and v is None for k,v in row.items()):
                output['处理结果']='金额待核；'+output['处理结果']
        outputs.append(output)
    if not rows and source_only:
        meta=snapshot.get('source_datasets',{}).get(dataset,{})
        outputs=[{'内容/订单':spec['name'],'分类':'资料状态','处理结果':meta.get('message') or ('当前范围没有记录' if meta.get('status')=='available' else '来源尚未接入，未当作零金额'),
                  '记录编号':f'{batch_id}:{dataset}:status','批次':str(batch_id),'你的备注':'','来源编号':'status','详情':json.dumps({k:v for k,v in meta.items() if k!='rows'},ensure_ascii=False)}]
    return outputs
