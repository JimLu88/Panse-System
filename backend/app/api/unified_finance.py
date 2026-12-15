"""Authenticated parallel financial workspace. No legacy write/switch endpoint."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.services.unified_finance_database import get_shadow_db as get_db
from app.dependencies import require_role
from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceRow
from app.services import unified_finance_catalog as catalog
from app.services import unified_finance_store as store

router=APIRouter(prefix='/api/unified-finance',tags=['unified-finance'],dependencies=[Depends(require_role('admin'))])


def batch_summary(row):
    if not row:
        return None
    return {'id':row.id,'status':row.status,'cutoff':row.cutoff,'source_version':row.source_version,
        'formula_version':row.formula_version,'verified_at':row.verified_at,'verification':row.verification}


def _checked_amounts(db, batch, dataset="months"):
    """Also guard old draft links after the workspace adopted Feishu readback."""
    from app.services.unified_finance_parameters import returned_rows
    required = batch.source_manifest.get("requires_feishu_amounts")
    if not required and not batch.verified_at:
        from app.models.unified_finance import UnifiedFinanceControl
        required = db.scalar(select(UnifiedFinanceControl.key).where(
            UnifiedFinanceControl.key.startswith("feishu_amounts:", autoescape=True)).limit(1)) is not None
    try:
        values = returned_rows(db, batch, dataset)
        if batch.source_manifest.get("feishu_cash_contract")==1:
            from app.services.unified_finance_bridge import RETURNS
            if dataset in RETURNS and dataset in batch.source_manifest["counts"] and values is None:
                raise ValueError("awaiting_feishu_cash")
        if required and values is None:
            if dataset in ("months", "orders") or returned_rows(db, batch, "months") is None:
                raise ValueError("awaiting_readback")
        return values
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, "本批尚无有效飞书回传，请查看上一核对批次") from exc


@router.get('/status')
def status(db:Session=Depends(get_db)):
    from app.services.unified_finance_triggers import status as trigger_status
    state=store.control(db,'publication')
    recent = select(UnifiedFinanceBatch).options(defer(UnifiedFinanceBatch.source_manifest)).order_by(UnifiedFinanceBatch.id.desc())
    latest = db.scalar(recent.limit(1))
    reviewed = db.scalar(recent.where(UnifiedFinanceBatch.verified_at.is_not(None),
        UnifiedFinanceBatch.verification["feishu_amounts_hash"].as_string().is_not(None)).limit(1))
    processing=store.control(db,'note_processing')
    verified_notes=store.control(db,'note_verification')
    bindings=store.control(db,'feishu_bindings')
    processed=verified_notes.revision if verified_notes else 0
    queue=trigger_status()
    return {'mode':'shadow','production_unchanged':True,'active_version_id':(state.payload if state else {}).get('batch_id'),
        'reviewed_batch':batch_summary(reviewed),'latest_batch':batch_summary(latest),'pending_notes_count':max(0,(state.revision if state else 0)-processed),
        'note_revision':state.revision if state else 0,'processed_note_revision':processed,
        'catalog_revision':bindings.revision if bindings else 0,
        'recalculation':{key:queue.get(key) for key in ('state','pending','revision','completed_revision','last_run_state','last_batch_id','error_code')},
        'attention_notes_count':int((processing.payload if processing else {}).get('attention_count',0))}


@router.get('/catalog')
def table_catalog(db:Session=Depends(get_db)):
    state=store.control(db,'feishu_bindings')
    return catalog.get_catalog(state.payload if state else None)


@router.get('/batches')
def batches(db:Session=Depends(get_db),limit:int=Query(30,ge=1,le=100)):
    return {'batches':[batch_summary(b) for b in db.scalars(select(UnifiedFinanceBatch).options(defer(UnifiedFinanceBatch.source_manifest)).order_by(UnifiedFinanceBatch.id.desc()).limit(limit))]}


@router.get('/batches/{batch_id}/archive')
def archive(batch_id:int,db:Session=Depends(get_db)):
    if not db.get(UnifiedFinanceBatch,batch_id):
        raise HTTPException(404,'没有这个核算批次')
    from app.services.unified_finance_database import state_directory
    root=state_directory().resolve()
    expected=root/'archives'/f'{batch_id}.json.gz'
    resolved=expected.resolve()
    if resolved!=expected or not resolved.is_file():
        raise HTTPException(404,'本批依据归档尚未生成')
    return FileResponse(resolved,media_type='application/gzip',
        filename=f'unified-finance-batch-{batch_id}.json.gz',headers={'Cache-Control':'no-store'})


def dataset_for(key):
    try:
        spec=catalog.get_table(key)
    except KeyError:
        raise HTTPException(404,'没有这个核对表')
    return spec,spec.get('dataset')


@router.get('/batches/{batch_id}/results')
def results(batch_id:int,table_key:str,from_month:str|None=Query(None,pattern=r'^\d{4}-\d{2}$'),
        to_month:str|None=Query(None,pattern=r'^\d{4}-\d{2}$'),offset:int=Query(0,ge=0),
        limit:int=Query(100,ge=1,le=500),year:int|None=Query(None,ge=2000,le=9999),
        category:str|None=Query(None,max_length=100),review_only:bool=False,db:Session=Depends(get_db)):
    try:
        for month in (from_month,to_month):
            if month:
                date.fromisoformat(month+'-01')
        if from_month and to_month and from_month>to_month:
            raise ValueError('reversed')
    except ValueError:
        raise HTTPException(422,'请选择有效月份，开始月份不能晚于结束月份')
    batch=db.get(UnifiedFinanceBatch,batch_id)
    if not batch:
        raise HTTPException(404,'没有这个核算批次')
    spec,dataset=dataset_for(table_key)
    if table_key == "calculation_15":
        return _period_results(db, batch, year, from_month, to_month, offset, limit, category, review_only)
    if year is not None and dataset != 'months':
        if any(m and int(m[:4]) != year for m in (from_month, to_month)):
            raise HTTPException(422,'起止月份须属于所选年度')
        from_month = from_month or f'{year:04d}-01'
        to_month = to_month or f'{year:04d}-12'
    actuals = _checked_amounts(db, batch, dataset)
    if dataset == "coupon_clearing" and dataset in batch.source_manifest.get("counts", {}) and actuals is None:
        raise HTTPException(409, '本批消费券尚未从飞书回传。')
    if dataset=='exception_cases':
        from app.services.unified_finance_cases import list_cases
        cases=list_cases(db,batch_id)
        values=[{**row,'date':row.get('last_checked_at','')[:10],
                 'description':row['source_id'],'category':row['status'],
                 'treatment':row['resolution']+'；'+row['action']} for row in cases]
        values = [row for row in values
                  if _matches_month(row, from_month, to_month)
                  and (category is None or row['category'] == category)
                  and (not review_only or row['state'] != 'resolved')]
        return {'batch_id':batch_id,'table_key':table_key,'dataset':dataset,
            'status':'reviewed' if cases else 'awaiting_verification','cutoff':batch.cutoff,
            'rows':values[offset:offset+limit],'total':len(values),'offset':offset,'limit':limit,
            'totals':{},'verification':batch.verification,'mode':'shadow','production_unchanged':True,
            'message':'程序持续核对并记录结果；原记录消失不会自动结案。',
            'overall_incomplete':not batch.source_manifest.get('complete',False)}
    monthly=dataset=='months'
    report_year=int(batch.source_manifest.get('report_year') or str(batch.cutoff)[:4])
    selected_year=year if year is not None else report_year
    if monthly and any(m and int(m[:4])!=selected_year for m in (from_month,to_month)):
        raise HTTPException(422,'起止月份须属于所选年度')
    query_dataset=('historical_months' if monthly and 'historical_months' in
        batch.source_manifest.get('counts',{}) else dataset)
    records = []
    if dataset:
        # ORDER BY id makes SQLite walk the whole batch. Read the contiguous
        # (batch_id, table_key, row_id) slice, then restore insertion order
        # for pagination. Still verify every row, including off-page rows.
        row = UnifiedFinanceRow
        records = db.execute(
            select(row.id, row.row_id, row.content_hash, row.payload)
            .where(row.batch_id == batch_id, row.table_key == query_dataset)
            .order_by(row.row_id)
        ).all()
        _check_archive_rows(batch, query_dataset, records)
        records.sort(key=lambda record: record.id)
    available_years=sorted({int(str(r.payload.get('month'))[:4]) for r in records
        if str(r.payload.get('month') or '')[:4].isdigit()}) if monthly else []
    if actuals is not None and (not isinstance(actuals,dict) or set(actuals)!={record.row_id for record in records}):
        raise HTTPException(409,'本批飞书结果不完整')
    selected=[]
    for record in records:
        row=dict(record.payload)
        if actuals is not None:
            remote = actuals[record.row_id]
            if 'coupon_clearing' in batch.source_manifest.get('counts',{}):
                from app.services.unified_finance_parameters import MONTH, SUMMARY
                required_columns = (set(MONTH.values()) if monthly else set(SUMMARY.values()) if dataset=='orders'
                                    else {'merchant_cents','coupon_clearing_cents','platform_credit_cents'})
                from app.services.unified_finance_bridge import RETURNS
                if dataset in RETURNS:
                    required_columns=set(RETURNS[dataset][2])
                    if dataset=="purchase_cost_allocations":
                        required_columns.update(row.keys() & {"allocated_cents","replaced_estimate_cents","bill_total_cents"})
                if not isinstance(remote,dict) or set(remote)!=required_columns:
                    raise HTTPException(409,'本批飞书回传金额列不完整')
            if not isinstance(remote,dict) or not remote or any(
                    k not in row or type(row[k]) is not type(v) or row[k]!=v for k,v in remote.items()):
                raise HTTPException(409,'飞书与本批归档金额不一致')
            row.update(remote)
        month=str(row.get('month') or row.get('date') or '')[:7]
        if monthly and not month.startswith(str(selected_year)+'-'):
            continue
        if not _matches_month(row, from_month, to_month):
            continue
        if category is not None and row.get('category') != category:
            continue
        if review_only and row.get('needs_review') is not True:
            continue
        filters=spec.get('row_filters',{})
        if any(row.get(k) not in v if isinstance(v,list) else row.get(k)!=v for k,v in filters.items()):
            continue
        row['id']=record.row_id
        selected.append(row)
    totals={}
    absent_months=[]
    if monthly:
        absent_months=_absent_months(selected_year,from_month,to_month,{r["month"] for r in selected})
        keys={k for row in selected for k in row if k.endswith('_cents')}
        for key in keys:
            values=[r.get(key) for r in selected]
            totals[key]=sum(values) if all(type(v) is int for v in values) else None
        if selected and actuals is not None and not category and not review_only:
            periods = _checked_amounts(db,batch,'ranges')
            if periods is None and 'coupon_clearing' in batch.source_manifest.get('counts',{}):
                raise HTTPException(409,'本批区间合计尚未从飞书回传。')
            if periods is not None:
                if not isinstance(periods,dict):
                    raise HTTPException(409,'本批区间格式不正确。')
                names = sorted(row["month"] for row in selected)
                remote = periods.get(names[0]+"~"+names[-1])
                from app.services.unified_finance_parameters import MONTH
                if (not isinstance(remote,dict) or set(remote)!=set(MONTH.values())
                        or any(type(totals.get(k)) is not type(v) or totals.get(k)!=v for k,v in remote.items())):
                    raise HTTPException(409,'飞书区间合计缺失或不一致')
                totals.update(remote)
    notes=store.latest_notes(db,dataset or table_key)
    from app.services.unified_finance_notes import note_statuses
    note_states=note_statuses(db,dataset or table_key)
    known_subtotals={}
    if monthly and not batch.source_manifest.get('complete',False):
        known_subtotals=dict(totals)
        # The engine marks the affected months unknown (all months if the
        # source has no usable date). An unrelated incomplete month must not
        # blank a fully known selected period's operating summary.
        scoped_unknown=any(type(record.payload.get('profit_cents',record.payload.get('net_profit_cents'))) is not int for record in records)
        if not scoped_unknown:
            # Older/inconsistent drafts have no monthly explanation for their
            # incomplete total; retain that uncertainty instead of inventing it.
            for key in ('revenue_cents','cost_cents','profit_cents'):
                totals[key]=None
    page=selected[offset:offset+limit]
    for row in page:
        row.update(notes.get(row['id'],{'note':'','row_version':0}))
        row.update(note_states.get(row['id'],{}))
    source_exists=dataset in batch.source_manifest.get('counts',{})
    source_status=batch.source_manifest.get('source_status',{}).get(dataset,{})
    return {'batch_id':batch_id,'table_key':table_key,'dataset':dataset,'status':source_status.get('status') or (batch.status if source_exists else 'source_not_connected'),
        'cutoff':batch.cutoff,'rows':page,'total':len(selected),'offset':offset,'limit':limit,'totals':totals,
        'source_dates':batch.source_manifest.get('source_dates',{}),'verification':batch.verification,
        'published_version_id':batch.id if batch.status=='published' else None,'mode':'shadow','production_unchanged':True,
        'overall_incomplete':not batch.source_manifest.get('complete',False),'known_subtotals':known_subtotals,
        'financial_status':source_status.get('financial_status'),'message':source_status.get('message'),
        'available_years':available_years,'report_year':report_year,'selected_year':selected_year,
        'missing_months':absent_months,
        'overview_totals':batch.source_manifest.get('totals',{})}


DRILLDOWN_METRICS = {'gross_cents':'订单实付', 'refund_cents':'退款', 'revenue_cents':'收入',
    'order_cost_cents':'订单成本', 'period_cost_cents':'期间费用', 'rent_cents':'房租', 'fixed_cost_cents':'固定费用',
    'cost_cents':'成本合计', 'profit_cents':'净利润'}


def _matches_month(row, first, last):
    if not (first or last):
        return True
    month=str(row.get('month') or row.get('date') or '')[:7]
    try:
        date.fromisoformat(month+'-01')
    except ValueError:
        return False
    return (not first or first<=month) and (not last or month<=last)


def _absent_months(year, first, last, present):
    return [m for n in range(1,13) if (m:=f'{year:04d}-{n:02d}') not in present
            and (not first or first<=m) and (not last or m<=last)]


def _period_results(db, batch, year, first, last, offset, limit, category, review_only):
    """Show individual sealed Feishu intervals. Overlapping intervals cannot be summed."""
    from app.services.unified_finance_parameters import month_ranges, MONTH
    if (category is not None or review_only or (first and last and first[:4]!=last[:4])
            or any(year is not None and m and int(m[:4])!=year for m in (first,last))):
        raise HTTPException(422,'请选择同一年度的起止月份，区间表不按费用分类筛选。')
    _checked_amounts(db,batch)
    periods=_checked_amounts(db,batch,'ranges')
    if periods is None:
        raise HTTPException(409,'此批次没有飞书区间回传，请使用月报查看已有月份。')
    key='historical_months' if 'historical_months' in batch.source_manifest['row_sets'] else 'months'
    months=_sealed_finance_rows(db,batch,key)
    if months is None or not isinstance(periods,dict):
        raise HTTPException(409,'区间来源缺失，请重新核对。')
    rows=[]
    try:
        for start, end, group in month_ranges(months):
            identity=start+'~'+end
            reported=periods[identity]
            if not isinstance(reported,dict) or set(reported)!=set(MONTH.values()):
                raise ValueError('columns')
            for column,value in reported.items():
                cells=[r[column] for r in group]
                expected=sum(cells) if all(type(c) is int for c in cells) else None
                if type(value) is not type(expected) or value!=expected:
                    raise ValueError('amount')
            rows.append(dict(id=identity,from_month=start,to_month=end,month_count=len(group),**reported))
        if len(rows)!=len(periods):
            raise ValueError('extra interval')
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409,'飞书区间与本批月报不一致，已拦截显示。') from exc
    selected=[r for r in rows if (year is None or int(r['from_month'][:4])==year)
              and (not first or r['from_month']==first) and (not last or r['to_month']==last)]
    return dict(batch_id=batch.id,table_key='calculation_15',dataset='ranges',status=batch.status,
                cutoff=batch.cutoff,rows=selected[offset:offset+limit],total=len(selected),
                offset=offset,limit=limit,totals={},verification=batch.verification,mode='shadow',
                overall_incomplete=not batch.source_manifest.get('complete',False),production_unchanged=True,
                message='每行是独立区间，月份可能重叠，不能把各行相加。')


def _sealed_finance_rows(db, batch, dataset):
    """Read and verify one immutable dataset; absence is different from empty."""
    manifest=batch.source_manifest
    if dataset not in manifest.get('row_sets',{}):
        return None
    records=db.execute(select(UnifiedFinanceRow.row_id,UnifiedFinanceRow.content_hash,UnifiedFinanceRow.payload)
        .where(UnifiedFinanceRow.batch_id==batch.id,
        UnifiedFinanceRow.table_key==dataset).order_by(UnifiedFinanceRow.row_id)).all()
    _check_archive_rows(batch,dataset,records)
    return [{**record.payload,'id':record.row_id} for record in records]


def _check_archive_rows(batch,dataset,records):
    manifest=batch.source_manifest
    if batch.result_hash!=store.digest(manifest.get("row_sets",{})):
        raise HTTPException(409,'本批存档索引已变，请重新核对。')
    if dataset not in manifest.get('row_sets',{}) and not records and dataset not in manifest.get('counts',{}):
        return
    pairs=[]
    for record in records:
        # Encode one row at a time with the C encoder, preserving the document
        # hash's exact format. Temporary encoding covers only this stored row;
        # entire annual snapshots keep the bounded streaming document encoder.
        row_digest=hashlib.sha256(json.dumps(record.payload,ensure_ascii=False,
            sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')).hexdigest()
        if row_digest!=record.content_hash:
            raise HTTPException(409,'本批来源记录校验不一致，请重新核查，不能用变更后的内容解释原金额。')
        pairs.append((record.row_id,record.content_hash))
    if (len(records)!=manifest.get('counts',{}).get(dataset)
            or store.digest(sorted(pairs))!=manifest['row_sets'][dataset]):
        raise HTTPException(409,'本批来源记录不完整，不能用剩余记录替代完整明细。')


@router.get('/batches/{batch_id}/parameters')
def batch_parameters(batch_id:int, db:Session=Depends(get_db)):
    batch=db.get(UnifiedFinanceBatch,batch_id)
    if not batch:
        raise HTTPException(404,'没有这个核算批次')
    _checked_amounts(db, batch)
    if batch.result_hash!=store.digest(batch.source_manifest.get("row_sets",{})):
        raise HTTPException(409,'本批参数存档校验失败')
    rows=_sealed_finance_rows(db,batch,"input_parameter_snapshot")
    if rows is None:
        return {"rules":None,"orders":[]}
    facts=_sealed_finance_rows(db,batch,"input_orders")
    if len(rows)!=1 or facts is None:
        raise HTTPException(409,'本批计价参数或订单快照不完整')
    orders=[{k:r.get(k) for k in ("id","gross_cents","order_date","income_deferred")}
            for r in facts if r.get("platform")=="小红书"]
    response={"rules":rows[0]["rules"],"orders":orders}
    if "master" in rows[0]:
        response["master"]=rows[0]["master"]
    if "cost_switches" in rows[0]:
        costs=_sealed_finance_rows(db,batch,"cost_resolutions")
        if costs is None:
            raise HTTPException(409,"缺少逐项核定存档")
        response.update(cost_switches=rows[0]["cost_switches"],costs=costs,
                        fee_rows=rows[0].get("fee_rows",[]),coupon_windows=rows[0].get("coupon_windows",[]))
    return response


@router.get('/batches/{batch_id}/drilldown')
def financial_drilldown(batch_id:int,
        metric:Literal['gross_cents','refund_cents','revenue_cents','order_cost_cents',
            'period_cost_cents','rent_cents','fixed_cost_cents','cost_cents','profit_cents'],
        from_month:str|None=Query(None,pattern=r'^\d{4}-\d{2}$'),
        to_month:str|None=Query(None,pattern=r'^\d{4}-\d{2}$'),
        scope:Literal['month','period']='period',
        year:int|None=Query(None,ge=2000,le=9999),offset:int=Query(0,ge=0),
        limit:int=Query(50,ge=1,le=200),db:Session=Depends(get_db)):
    """Explain a stored total with signed stored rows, never recalculate prices."""
    batch=db.get(UnifiedFinanceBatch,batch_id)
    if not batch:raise HTTPException(404,'没有这个核算批次')
    manifest=batch.source_manifest
    _checked_amounts(db, batch)
    if batch.result_hash!=store.digest(manifest.get('row_sets',{})):
        raise HTTPException(409,'本批存档校验不一致，暂不能展开金额依据。')
    selected_year=year if year is not None else int(manifest.get('report_year') or str(batch.cutoff)[:4])
    first=from_month or f'{selected_year}-01';last=to_month or f'{selected_year}-12'
    try:
        for value in (first,last):date.fromisoformat(value+'-01')
        if first>last or any(int(value[:4])!=selected_year for value in (first,last)):
            raise ValueError('scope')
        if scope=='month' and first!=last:raise ValueError('single_month_required')
    except ValueError:
        raise HTTPException(422,'请选择同一年度内的有效月份范围，开始月份不能晚于结束月份。')
    cache={}
    def read(key):
        if key not in cache:cache[key]=_sealed_finance_rows(db,batch,key)
        return cache[key]
    month_key='historical_months' if 'historical_months' in manifest.get('row_sets',{}) else 'months'
    all_months=read(month_key)
    monthly=[r for r in (all_months or []) if first<=str(r.get('month',''))<=last]
    month_ids=[r['month'] for r in monthly]
    if len(month_ids)!=len(set(month_ids)):
        raise HTTPException(409,'本批同一月份有多份汇总，不能选择其中一份作为依据。')
    month_set=set(month_ids)
    aliases={'rent_cents':'fixed_cost_cents','profit_cents':'net_profit_cents'}
    if metric=='fixed_cost_cents' and any(r.get('fixed_scope')!='all_fixed_v1' for r in monthly):
        raise HTTPException(409,'历史批次只存了房租口径，请从期间费用核对人工。')
    amounts=[r.get(metric,r.get(aliases.get(metric,''))) for r in monthly]
    expected=sum(amounts) if amounts and all(type(v) is int for v in amounts) else None
    # Match the existing results endpoint's older-draft uncertainty semantics.
    if (scope=='period' and not manifest.get('complete',False) and metric in ('revenue_cents','cost_cents','profit_cents')
            and not any(type(r.get('profit_cents',r.get('net_profit_cents'))) is not int for r in (all_months or []))):
        expected=None
    required=[]
    if metric in ('gross_cents','revenue_cents','profit_cents'):required.append('orders')
    if metric in ('refund_cents','revenue_cents','profit_cents'):required.append('refunds')
    if metric in ('order_cost_cents','period_cost_cents','rent_cents','fixed_cost_cents','cost_cents','profit_cents'):required.append('components')
    missing=[];details=[];missing_summary_months=set()
    if all_months is None:missing.append(month_key)
    def input_index(dataset):
        values={};keys={}
        for key in ('formula_input_'+dataset,'input_'+dataset):
            rows=read(key)
            for row in rows or []:
                if row['id'] not in values:
                    values[row['id']]=row;keys[row['id']]=key
        return values,keys
    for dataset in required:
        source=read(dataset)
        if source is None:
            missing.append(dataset);continue
        inputs,input_keys=input_index(dataset)
        fixed,fixed_keys=input_index('fixed_expenses') if dataset=='components' else ({},{})
        budgets,budget_keys=input_index('budgets') if dataset=='components' else ({},{})
        spans=read('formula_rows') if dataset=='components' else []
        by_component={}
        for span in spans or []:
            by_component.setdefault(str(span.get('component_id')),[]).append(span)
        for row in source:
            month=str(row.get('month',''))
            if not first<=month<=last:continue
            order_id=row['id'] if dataset=='orders' else row.get('order_id')
            is_period=row.get('order_id') is None
            is_rent=row.get('category')=='rent' or bool(row.get('fixed_source_id') and '房租' in str(row.get('category')))
            if dataset=='components':
                if metric=='order_cost_cents' and is_period:continue
                if metric=='period_cost_cents' and not is_period:continue
                if metric=='fixed_cost_cents' and not (row.get('fixed_source_id') or row.get('category')=='rent'):continue
                if metric=='rent_cents' and (not is_period or not is_rent):continue
            if month not in month_set:missing_summary_months.add(month)
            amount=row.get('gross_cents' if dataset=='orders' else 'amount_cents' if dataset=='refunds' else 'cost_cents')
            sign=-1 if (dataset=='refunds' and metric!='refund_cents') or (dataset=='components' and metric=='profit_cents') else 1
            origin=inputs.get(row['id'])
            origin_key=input_keys.get(row['id'])
            coverage=by_component.get(row['id'],[])
            if origin is None and dataset=='components' and row.get('fixed_source_id'):
                fixed_id=str(row['fixed_source_id'])
                origin=fixed.get(fixed_id);origin_key=fixed_keys.get(fixed_id)
            budget_ids={str(span['budget_id']) for span in coverage if span.get('budget_id') is not None}
            if origin is None and dataset=='components' and len(budget_ids)==1:
                budget_id=next(iter(budget_ids))
                origin=budgets.get(budget_id);origin_key=budget_keys.get(budget_id)
            evidence={'stored_result':row,'input_dataset':origin_key if origin is not None else None,
                'original_input':origin,'coverage':coverage}
            category='订单实付' if dataset=='orders' else '退款' if dataset=='refunds' else row.get('category')
            if dataset=='orders' and row.get('refund_excess_cents'):
                category+=f"（退款多于实付 {row['refund_excess_cents']/100:.2f} 元，试算已扣，待核）"
            details.append({'id':dataset+':'+row['id'],'dataset':dataset,'source_row_id':row['id'],
                'month':month,'order_id':order_id,'category':category,
                'scope':'收入' if dataset=='orders' else '退款' if dataset=='refunds' else '期间费用' if is_period else '订单成本',
                'amount_cents':amount if type(amount) is int else None,
                'contribution_cents':sign*amount if type(amount) is int else None,'sign':sign,
                'actual_cents':row.get('actual_cents') if dataset=='components' else None,
                'reserve_cents':row.get('reserve_cents') if dataset=='components' else None,
                'source_evidence_available':origin is not None,
                'evidence_status':'已存档计算输入' if origin is not None else '本批仅存结果明细，计算输入未存档',
                'evidence':evidence})
    details.sort(key=lambda r:(r['month'],r['scope'],r['id']))
    known=sum(r['contribution_cents'] for r in details if type(r['contribution_cents']) is int)
    unknown=sum(r['contribution_cents'] is None for r in details)
    detail_total=known if monthly and not missing and not missing_summary_months and unknown==0 else None
    difference=detail_total-expected if detail_total is not None and expected is not None else None
    matched=difference==0 if difference is not None else False
    return {'batch_id':batch.id,'cutoff':batch.cutoff,'metric':metric,'scope':scope,'label':DRILLDOWN_METRICS[metric],
        'selected_year':selected_year,'from_month':first,'to_month':last,'months':sorted(month_set),
        'missing_months':_absent_months(selected_year,first,last,month_set),
        'expected_cents':expected,'detail_total_cents':detail_total,'known_subtotal_cents':known,
        'difference_cents':difference,'matched':matched,'unknown_amount_count':unknown,
        'missing_datasets':missing,'missing_summary_months':sorted(missing_summary_months),
        'missing_source_evidence_count':sum(not r['source_evidence_available'] for r in details),
        'rows':details[offset:offset+limit],'total':len(details),'offset':offset,'limit':limit,
        'note':'固定费用含房租和人工，已计入期间费用。' if metric=='fixed_cost_cents' else
            '房租已包含在期间费用中，仅列出对应子项。' if metric=='rent_cents' else
            '逐笔贡献直接来自本批存档；合计相等不代表凭证已经全部核实。',
        'read_only':True,'production_unchanged':True}


class NoteIn(BaseModel):
    batch_id:int
    table_key:str=Field(max_length=128)
    row_id:str=Field(max_length=255)
    note:str=Field(max_length=4000)
    expected_row_version:int=Field(ge=0)
    force_revision:bool=False


@router.post('/notes')
def save_note(payload:NoteIn,db:Session=Depends(get_db),user=Depends(require_role('admin'))):
    spec,dataset=dataset_for(payload.table_key)
    if not catalog.can_write_note(payload.table_key) or not dataset:
        raise HTTPException(400,'这个表只展示来源状态，不接收财务备注')
    from app.services.unified_finance_notes import _record
    record=_record(db,payload.batch_id,dataset,payload.row_id)
    if not record:
        raise HTTPException(404,'备注对应的原记录不存在')
    try:
        from app.services.unified_finance_notes import save_note as save_reconciliation_note
        row=save_reconciliation_note(db,batch_id=payload.batch_id,table_key=dataset,
            row_id=payload.row_id,note=payload.note,
            expected_revision=payload.expected_row_version,author=user.username,origin='erp',
            force_revision=payload.force_revision)
        db.commit()
    except ValueError as exc:
        db.rollback();raise HTTPException(409,str(exc))
    return {'note_id':row.id,'status':'saved_pending_reconciliation','row_version':row.revision}


def _period_message(code):
    labels={
        'verified_published_batch_required':'本批尚未完成正式复核发布。',
        'current_published_batch_required':'请选择当前已发布批次，旧批次不能作为新的月结依据。',
        'month_not_complete_at_batch_cutoff':'本批资料还没有覆盖这个完整月份。',
        'notes_changed_since_batch_verification':'备注已有变更，须等新一批核对完成。',
        'account_controls_missing':'这个月份尚未生成账户原账单核对结果。',
        'account_controls_not_verified':'账户原账单还有未核清项目，不能关账。',
        'full_month_controls_required_to_close':'目前只有截至日核对，完整月账单通过后才能关账。',
        'month_result_missing_or_duplicate':'本批没有唯一、完整的该月经营结果。',
        'invalid_integer_fen':'本月仍有待核金额，不能关账。',
        'period_revision_conflict':'月结记录刚有变化，请刷新后重新查看；填写的说明仍可保留。',
        'period_already_closed':'这个月已经关账；有新依据时请使用重述。',
        'period_not_closed':'这个月尚未关账，不能重述。',
        'restatement_requires_newer_batch':'重述需要比原记录更新的已核对批次。',
        'recalculation_pending':'新的财务资料正在等待核对，完成后才能关账或重述。',
        'full_month_original_statement_missing':'缺少覆盖整月或所选截至时点的原始账单。',
        'raw_normalized_cash_scope_difference':'原流水与本批规范化流水范围不同，须先核实。',
        'invalid_or_undated_erp_cash':'存在日期或金额尚未核实的流水。',
        'original_rows_missing_or_changed_in_erp':'原账单有流水未正确进入ERP。',
        'erp_rows_absent_from_original':'ERP中有流水未在该原账单找到。',
        'original_balance_not_closed':'原账单期初加收入减支出与期末余额不相等。',
    }
    if code in labels:return labels[code]
    prefix,_,field=code.partition(':')
    names={'opening_cents':'期初余额','closing_cents':'期末余额','row_count':'流水笔数',
        'income_cents':'收入合计','expense_cents':'支出合计','coverage_start':'账单开始时间','coverage_end':'账单截止时间'}
    if prefix=='missing_or_invalid_control':return f'原账单缺少可核验的{names.get(field,field)}。'
    if prefix in ('original_control_mismatch','erp_control_mismatch'):return f'{names.get(field,field)}与原账单控制合计不相等。'
    return '该项依据仍需核查（'+code+'）。'


@router.get('/batches/{batch_id}/account-controls')
def account_controls(batch_id:int,db:Session=Depends(get_db)):
    from app.services import unified_finance_period_control as periods
    batch = db.get(UnifiedFinanceBatch,batch_id)
    if not batch:raise HTTPException(404,'没有这个核算批次')
    _checked_amounts(db, batch)
    try:result=periods.list_account_controls(db,batch_id)
    except ValueError as exc:raise HTTPException(409,_period_message(str(exc)))
    for month in result['months']:
        for control in month.get('controls',{}).values():
            control['issue_messages']=[_period_message(code) for code in control.get('issues',[])]
            # Raw workbook cell proofs remain in the sealed archive, not the
            # ordinary six-column account view.
            if 'fragment_check' in control:
                control['fragment_check'].pop('document_hashes',None)
            control['recovered_date_count']=len(control.pop('date_recoveries',[]))
    return result


@router.get('/periods')
def periods_status(db:Session=Depends(get_db)):
    from app.services.unified_finance_period_control import period_status
    try:return period_status(db)
    except ValueError as exc:raise HTTPException(409,_period_message(str(exc)))


@router.get('/periods/report')
def periods_report(from_month:str,to_month:str,view:str='original',db:Session=Depends(get_db)):
    from app.services import unified_finance_period_control as periods
    try:
        first,_=periods._month(from_month);last,_=periods._month(to_month)
        count=(last.year-first.year)*12+last.month-first.month+1
        if not 1<=count<=120:raise ValueError('invalid_report_range')
        months=[f'{(first.year*12+first.month-1+i)//12:04d}-{(first.month-1+i)%12+1:02d}' for i in range(count)]
        return periods.period_report(db,months=months,view=view)
    except ValueError as exc:raise HTTPException(422,'请选择有效月份范围和原报/重述口径。' if str(exc) in ('invalid_month','invalid_report_range','invalid_period_view') else _period_message(str(exc)))


def _period_readiness(db,month,batch_id,state):
    from app.services import unified_finance_period_control as periods
    from app.services.unified_finance_triggers import status as queue_status
    reasons=[]
    if queue_status().get('pending'):reasons.append('recalculation_pending')
    try:periods._candidate(db,month,batch_id)
    except ValueError as exc:reasons.append(str(exc))
    newer=not state['events'] or batch_id>state['events'][-1]['batch_id']
    if state['events'] and not newer:reasons.append('restatement_requires_newer_batch')
    return {'can_close':not reasons and state['status']=='open',
        'can_restate':not reasons and state['status']=='closed' and newer,
        'reasons':[{'code':code,'message':_period_message(code)} for code in dict.fromkeys(reasons)]}


@router.get('/periods/{month}')
def period_detail(month:str,batch_id:int=Query(gt=0),db:Session=Depends(get_db)):
    from app.services import unified_finance_period_control as periods
    if not db.get(UnifiedFinanceBatch,batch_id):raise HTTPException(404,'没有这个核算批次')
    try:
        state=periods.get_period(db,month)
        return {**state,'readiness':_period_readiness(db,month,batch_id,state)}
    except ValueError as exc:raise HTTPException(422,_period_message(str(exc)))


class PeriodActionIn(BaseModel):
    batch_id:int=Field(gt=0)
    expected_revision:int=Field(ge=0)
    reason:str=Field(min_length=1,max_length=2000)
    request_id:str=Field(min_length=1,max_length=128)


def _period_action(month,payload,db,user,operation):
    from app.services import unified_finance_period_control as periods
    from app.services.unified_finance_triggers import status as queue_status
    try:
        state=periods.get_period(db,month)
        replay=any(e.get('request_id')==payload.request_id for e in state['events'])
        if not replay and queue_status().get('pending'):raise ValueError('recalculation_pending')
        function=periods.close_period if operation=='close' else periods.restate_period
        result=function(db,month=month,batch_id=payload.batch_id,expected_revision=payload.expected_revision,
            actor=user.username,reason=payload.reason,request_id=payload.request_id)
        db.commit();return result
    except ValueError as exc:
        db.rollback();raise HTTPException(409,_period_message(str(exc)))


@router.post('/periods/{month}/close')
def close_finance_period(month:str,payload:PeriodActionIn,db:Session=Depends(get_db),user=Depends(require_role('admin'))):
    return _period_action(month,payload,db,user,'close')


@router.post('/periods/{month}/restate')
def restate_finance_period(month:str,payload:PeriodActionIn,db:Session=Depends(get_db),user=Depends(require_role('admin'))):
    return _period_action(month,payload,db,user,'restate')
