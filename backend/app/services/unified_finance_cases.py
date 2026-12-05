"""Persistent follow-up of verified shadow exceptions; never creates money facts."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.models.unified_finance import UnifiedFinanceControl
from app.services import unified_finance_store as store

KEY='exception_cases'
LABELS={'open':'等待补齐依据','reopened':'重新出现，继续核对',
        'source_missing':'原记录已不在本批，去向仍待核','scope_changed':'核查范围变化，保留原问题',
        'rule_changed':'规则变化，原问题继续保留','awaiting_evidence':'本批未再报错，仍需有据复核',
        'resolved':'已由新凭据复核通过'}


def case_key(row):
    # The old error ID ends in a list ordinal, which changes as errors disappear.
    value=str(row.get('code',''))+'\0'+str(row.get('source_id',''))
    if not row.get('code') or not row.get('source_id'):
        raise ValueError('exception_stable_source_required')
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _scope(snapshot):
    return store.digest({k:snapshot.get(k) for k in ('scope','financial_history_start_year')})


def _case_source(source):
    # This producer uses its stable gap ID as the exception source. Resolve
    # only its exact known shape, not arbitrary colon-separated user strings.
    match=re.fullmatch(r'expense_category_unverified:(cash-expense:\d+)',source)
    if match:return match.group(1)
    match=re.fullmatch(r'unmatched_cash_order:(alipay:\d+)',source)
    return match.group(1) if match else source


def _purchase_refund_order_resolved(case,snapshot,result):
    if case.get('code')!='unmatched_cash_order':return False
    from app.services.unified_finance_settlement_evidence import fully_refunded_pending_purchases
    norm=snapshot.get('normalized',{})
    key=_case_source(case['source_id'])
    proofs=fully_refunded_pending_purchases(snapshot.get('tables',{}),norm.get('cash_events',[]))
    matches=[p for p in proofs.values() if p.get('legacy_purchase_refund')
             and key in p['refund_cash_event_ids']]
    if len(matches)!=1:return False
    proof=matches[0];original=proof['payment_cash_event_id']
    saved=[p for p in norm.get('payments',[]) if p.get('cash_event_id')==original]
    if len(saved)!=1 or saved[0].get('full_refund')!=proof:return False
    refs=proof['refund_cash_event_ids']
    if saved[0].get('refund_cash_event_ids')!=refs:return False
    payments=[p for p in result.get('datasets',{}).get('payments',[]) if p['id']==saved[0]['id']]
    if len(payments)!=1:return False
    paid=payments[0];amount=proof['original_amount_cents']
    if not (paid.get('paid_cents')==paid.get('refunded_cents')==amount
            and paid.get('available_cents')==paid.get('unallocated_cents')==paid.get('allocated_cents')==0):return False
    identities={original,*refs,saved[0]['id'],original.replace('alipay:','cash-expense:')}
    if any(_case_source(str(e.get('source_id',''))) in identities
           for e in result.get('datasets',{}).get('exceptions',[])):return False
    if proof['original_category']=='other':
        component=next((c for c in result['datasets'].get('components',[])
                        if c['id']==original.replace('alipay:','cash-expense:')), {})
        return component.get('cost_cents')==0 and component.get('all_confirmed') is True
    return not any(c.get('source_basis',{}).get('source_id')==proof['payment_source_id']
                   for c in norm.get('components',[]))


def _full_refund_resolved(case,snapshot,result):
    if case.get('code')!='expense_category_unverified':return False
    key=_case_source(case['source_id'])
    norm=snapshot.get('normalized',{})
    component=next((c for c in norm.get('components',[]) if c['id']==key),None)
    if not component:return False
    proof=component.get('source_basis',{}).get('full_refund') or {}
    if proof.get('source')!='exact_full_refund_of_pending_purchase':return False
    amount=proof.get('original_amount_cents')
    if type(amount) is not int or amount<=0:return False
    original=proof.get('payment_cash_event_id')
    from app.services.unified_finance_settlement_evidence import fully_refunded_pending_purchases
    verified=fully_refunded_pending_purchases(snapshot.get('tables',{}),norm.get('cash_events',[]))
    if verified.get(original)!=proof:return False
    refs=proof.get('refund_cash_event_ids',[])
    if not refs or len(refs)!=len(set(refs)) or original in refs:return False
    events={e['id']:e for e in norm.get('cash_events',[])}
    cash=events.get(original,{})
    credits=[events.get(ref,{}) for ref in refs]
    raw_sources=_present_sources({'tables':snapshot.get('tables',{})})
    if (cash.get('amount_cents')!=-amount or cash.get('source_id')!=proof.get('payment_source_id')
            or proof.get('payment_source_id') not in raw_sources
            or any(c.get('source_id') not in raw_sources for c in credits)
            or any(type(c.get('amount_cents')) is not int or c['amount_cents']<=0
                   or c.get('account_id')!=cash.get('account_id') for c in credits)
            or sum(c['amount_cents'] for c in credits)!=amount):return False
    payments={p['id']:p for p in result.get('datasets',{}).get('payments',[])}
    payment=payments.get('payment:'+str(original),{})
    saved=next((p for p in norm.get('payments',[]) if p.get('cash_event_id')==original),{})
    if (saved.get('refund_cash_event_ids')!=refs or payment.get('paid_cents')!=amount
            or payment.get('refunded_cents')!=amount or payment.get('available_cents')!=0):return False
    actual=next((c for c in result.get('datasets',{}).get('components',[]) if c['id']==key),{})
    return actual.get('cost_cents')==0 and actual.get('all_confirmed') is True


def _present_sources(snapshot):
    found=set()
    for rows in snapshot.get('normalized',{}).values():
        if not isinstance(rows,list):continue
        for row in rows:
            if isinstance(row,dict):
                for key in ('id','source_id'):
                    if row.get(key) is not None:found.add(str(row[key]))
    for table,rows in snapshot.get('tables',{}).items():
        if not isinstance(rows,list):continue
        for row in rows:
            if isinstance(row,dict) and row.get('id') is not None:
                found.add(f'{table}:{row["id"]}')
    return found


def next_review(observed_at):
    now=datetime.fromisoformat(observed_at)
    if now.tzinfo is None:raise ValueError('exception_review_timezone_required')
    now=now.astimezone(ZoneInfo('Asia/Shanghai'))
    following=now.replace(hour=22,minute=25,second=0,microsecond=0)
    if following<=now:following+=timedelta(days=1)
    return following.isoformat()


def linked_reserve(source_id,snapshot,result):
    identities={source_id,_case_source(source_id)}
    for component in snapshot.get('normalized',{}).get('components',[]):
        if source_id in {str(component.get(k,'')) for k in ('id','source_id')}:
            identities.add(str(component.get('id')))
    matches=[row for row in result.get('datasets',{}).get('components',[])
             if str(row.get('id')) in identities]
    if len(matches)==1:
        row=matches[0]
        return {'component_id':row['id'],'reserve_cents':row.get('reserve_cents'),
                'cost_cents':row.get('cost_cents'),'actual_cents':row.get('actual_cents')}
    return {'reserve_cents':None,'reason':'需回到关联订单或费用核对保留金额，未猜为零'}


def source_proofs(snapshot,sources):
    """Bind each case to its own facts and directly linked evidence, not other orders."""
    aliases={key:{key,_case_source(key)} for key in sources};proofs={key:[] for key in sources}
    def financial(row):
        return {k:v for k,v in row.items() if k not in ('created_at','updated_at','observed_at')}
    for table,rows in snapshot.get('tables',{}).items():
        if not isinstance(rows,list):continue
        for row in rows:
            if not isinstance(row,dict):continue
            identity=f'{table}:{row.get("id")}'
            if identity in proofs:
                proofs[identity].append(store.digest(financial(row)))
                aliases[identity].update(str(row[k]) for k in ('order_no','transaction_no') if row.get(k))
    normalized=[r for values in snapshot.get('normalized',{}).values() if isinstance(values,list)
                for r in values if isinstance(r,dict)]
    for row in normalized:
        for key in ('id','source_id'):
            source=str(row.get(key,''))
            if source in aliases:
                aliases[source].update(str(row[k]) for k in ('id','source_id') if row.get(k))
    owners={}
    for source,values in aliases.items():
        for value in values:owners.setdefault(value,set()).add(source)
    keys=('id','source_id','order_id','related_order_id','component_id','payment_id','cash_event_id','budget_id','reverses_event_id')
    for row in normalized:
        linked=set()
        for key in keys:linked.update(owners.get(str(row.get(key,'')),set()))
        if linked:
            fingerprint=store.digest(financial(row))
            for source in linked:proofs[source].append(fingerprint)
    return {key:store.digest(sorted(set(values))) for key,values in proofs.items()}


def plan_cases(previous, snapshot, result, *, batch_id, observed_at):
    """Only called after a fresh complete external readback, even for incomplete books.

    Disappearance alone cannot close a case: its original source must still be
    present, the scope must match, and no exception for that source may remain.
    Exact full-refund payment proof can resolve its own provisional-expense
    case across a later cutoff or rule revision; it is positive new evidence.
    This records a passed rule check, not an invented proof of payment.
    """
    if type(batch_id) is not int or batch_id<1:raise ValueError('invalid_case_batch')
    prior_batch=int(previous.get('last_batch_id',0))
    if batch_id<prior_batch:raise ValueError('late_case_batch_cannot_replace_newer')
    if batch_id==prior_batch:return copy.deepcopy(previous)
    if previous.get('cutoff') and snapshot.get('as_of') and snapshot['as_of']<previous['cutoff']:
        raise ValueError('earlier_case_cutoff_cannot_replace_current')
    groups={};by_source=set()
    for error in result.get('datasets',{}).get('exceptions',[]):
        identity=case_key(error)
        groups.setdefault(identity,[]).append(error)
        by_source.add(str(error['source_id']))
    cases=copy.deepcopy(previous.get('cases',{}))
    current_source_identities={_case_source(s) for s in by_source}
    current_scope=_scope(snapshot);present=_present_sources(snapshot)
    basis_hashes=source_proofs(snapshot,by_source|{r['source_id'] for r in cases.values()})
    rule_version=snapshot.get('implementation_hash') or snapshot.get('formula_version') or 'unspecified'
    deadline=next_review(observed_at)
    for identity,errors in groups.items():
        old=cases.get(identity,{});item=errors[0]
        state='reopened' if old.get('state')=='resolved' else ('reopened' if old.get('state')=='reopened' else 'open')
        actions=list(dict.fromkeys(str(e.get('action') or '核对原始凭证和归属') for e in errors))
        row={**old,'id':identity,'source_id':str(item['source_id']),'code':str(item['code']),
            'state':state,'status':LABELS[state],'first_batch_id':old.get('first_batch_id',batch_id),
            'last_batch_id':batch_id,'first_seen_at':old.get('first_seen_at',observed_at),
            'last_checked_at':observed_at,'next_recheck_at':deadline,'scope_hash':current_scope,
            'basis_hash':basis_hashes[str(item['source_id'])],'rule_version':rule_version,
            'message':'；'.join(dict.fromkeys(str(e.get('message','')) for e in errors)),
            'action':'；'.join(actions),'responsibility':'财务核对入口；程序跟踪复核',
            'next_action':'新账单或备注更新后自动复核；每日22:25兜底',
            'review_count':int(old.get('review_count',0))+1,
            'blocking':any(e.get('blocking',True) for e in errors),
            'resolution':'尚未核清；已有预估或实际费用继续保留，不因异常清零',
            'retained_amount':linked_reserve(str(item['source_id']),snapshot,result),
            'source_error_ids':[e.get('id') for e in errors]}
        if state=='reopened':row['resolved_at']=None
        cases[identity]=row
    for identity,row in cases.items():
        if identity in groups or row.get('state')=='resolved':continue
        source=row['source_id']
        basis_hash=basis_hashes[source]
        confirmed_refund=(_case_source(source) in present
            and _case_source(source) not in current_source_identities
            and (_full_refund_resolved(row,snapshot,result)
                 or _purchase_refund_order_resolved(row,snapshot,result)))
        if confirmed_refund:
            # Positive exact payment/refund proof survives a later cutoff or
            # implementation revision; mere disappearance still never does.
            state='resolved';reason=('购买退款已按同笔原付款全额核销，不是客户付款，无需补销售订单'
                if row['code']=='unmatched_cash_order' else
                '原支出已由同笔全额退款核销，待核预留已冲回，无需再补用途备注')
            row['action']='已自动核销；保留原付款、退款及同笔匹配依据供查阅'
            row['retained_amount']=linked_reserve(source,snapshot,result)
        elif row.get('scope_hash')!=current_scope:
            state='scope_changed';reason='核对范围变化，不能仅因本批未出现而关闭'
        elif _case_source(source) not in present:
            state='source_missing';reason='原始记录没有出现在本批；保留核查原记录去向'
        elif _case_source(source) in current_source_identities:
            state='open';reason='同一原始记录仍有其他问题，继续核查'
        elif row.get('rule_version')!=rule_version:
            state='rule_changed';reason='核对规则已改变；仅未再报错不能证明原账已核清，保留原问题'
            row['previous_rule_version']=row.get('rule_version')
            row['rule_version']=rule_version;row['basis_hash']=basis_hash
        elif row.get('basis_hash')==basis_hash:
            state='awaiting_evidence';reason='原事实未变，本批未再报错；尚无新的核清依据'
        else:
            state='resolved';reason=f'原记录仍在本批；第{batch_id}批新凭据和规则复核通过，原问题未再出现'
        row.update(state=state,status=LABELS[state],resolution=reason,last_batch_id=batch_id,
                   last_checked_at=observed_at,review_count=int(row.get('review_count',0))+1,
                   next_recheck_at=None if state=='resolved' else deadline)
        if state=='resolved':row['resolved_at']=observed_at;row['resolution_batch_id']=batch_id
    return {'last_batch_id':batch_id,'cutoff':snapshot.get('as_of'),'checked_at':observed_at,'cases':cases,
            'open_count':sum(r['state']!='resolved' for r in cases.values()),
            'resolved_count':sum(r['state']=='resolved' for r in cases.values())}


def reconcile_cases(db, snapshot, result, *, batch_id, observed_at):
    publication=store._publication_write(db,increment=False)
    if publication.revision!=snapshot.get('note_revision',0):
        raise ValueError('notes_changed_before_case_reconciliation')
    row=db.get(UnifiedFinanceControl,KEY,populate_existing=True)
    previous=row.payload if row else {}
    following=plan_cases(previous,snapshot,result,batch_id=batch_id,observed_at=observed_at)
    if following==previous:return following
    if row is None:
        row=UnifiedFinanceControl(key=KEY,revision=0,payload={});db.add(row)
    row.payload=following;row.revision+=1
    archive_key=KEY+':'+str(batch_id)
    archived=store.control(db,archive_key,lock=True)
    if archived and archived.payload!=following:
        raise ValueError('immutable_case_history_changed')
    if archived is None:
        db.add(UnifiedFinanceControl(key=archive_key,revision=1,payload=copy.deepcopy(following)))
    db.flush()
    return following


def list_cases(db,batch_id=None):
    row=store.control(db,KEY if batch_id is None else KEY+':'+str(batch_id))
    return sorted(copy.deepcopy(list((row.payload if row else {}).get('cases',{}).values())),
                  key=lambda r:(r.get('state')=='resolved',r['source_id'],r['code']))


def projection(rows,batch_id):
    output=[]
    for case in rows:
        reserve=case.get('retained_amount',{}).get('reserve_cents')
        reserve_text=(f'；关联预留{reserve/100:.2f}元' if type(reserve) is int else '；关联预留金额见原费用记录')
        output.append({'记录编号':f'{batch_id}:case:{case["id"]}','批次':str(batch_id),
            '内容/订单':case['source_id'],'日期':case['last_checked_at'][:10],
            '分类':case['status'],'处理结果':case['resolution']+'；'+case['action']+reserve_text,
            '来源编号':case['source_id'],'详情':json.dumps(case,ensure_ascii=False)})
    return output
