"""One auditable review item per payment; never posts a cost or sends messages."""
from decimal import Decimal

from sqlalchemy import select
from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.services import exception_service

FLOW_TYPE = 'finance_flow_review'


DEFAULT_COST = '未完成成本归属核对；分类和异常记录本身不新增费用'
FLOW_OWNER = '财务复核'
FLOW_ACTION = '由财务核对原凭证和已计成本。补充资料只看飞书现有清单，勿另行填报或重复扣费。'


def review_route(*, flow_id, amount, checked_at, review_index):
    """Attach a dated reference only. An answer is neither payment nor settlement."""
    key = f'alipay:{flow_id}'
    match = review_index.get(key)
    amount = Decimal(str(amount))
    if not amount.is_finite() or not checked_at:
        raise ValueError('缺有效金额或核对时间')
    route = dict(source=key, checked_at=checked_at, state='internal')
    if match is None:
        return route
    item, cents, replied = match
    if (item not in ('已扣杂费', '付款归属') or type(cents) is not int
            or cents <= 0 or amount >= 0 or -amount * 100 != cents or type(replied) is not bool):
        raise ValueError('来源金额或核对项目不一致')
    return dict(route, state='answered' if replied else 'listed', item=item, cents=cents)


def upsert(db, *, source_table, source_pk, exception_type, description, action, context):
    rows = db.scalars(select(DataException).where(
        DataException.source_table == source_table,
        DataException.source_pk == str(source_pk),
        DataException.exception_type == exception_type).order_by(DataException.id.desc())).all()
    if rows:
        row = rows[0]
        # A refreshed evidence index does not erase a person's resolution.
        if row.status != 'open':
            return row, False
        if exception_type == FLOW_TYPE:
            old = row.context or {}
            route = old.get('review_route')
            if route:
                unchanged = all(old.get(k) == context.get(k) for k in
                                ('flow_id', 'transaction_no', 'account', 'amount'))
                if not unchanged:
                    # Retain the former match for audit only.
                    context['review_route'] = {'state': 'changed', 'previous': route}
                else:
                    if not context.get('evidence'):
                        context['evidence'] = old.get('evidence', [])
                    if context.get('cost_status') == DEFAULT_COST and old.get('cost_status'):
                        context['cost_status'] = old['cost_status']
                    if old.get('review_route', {}).get('preserve_reason'):
                        description, action = row.description, row.suggestion_action
        row.description = description
        row.suggestion_action = action
        row.context = {**(row.context or {}), **context}
        return row, False
    return exception_service.record(db, source_table=source_table, source_pk=str(source_pk),
        exception_type=exception_type, description=description,
        suggestion_action=action, context=context), True


def flow_review(db, flow, *, reason=None, category=None, cost_status=None, evidence=None):
    ctx = {'account': flow.account, 'flow_id': flow.id, 'transaction_no': flow.transaction_no,
           'amount': str(flow.amount), 'transaction_time': str(flow.transaction_time),
           # The Alipay merchant reference can denote a recharge, a service or
           # a purchase. Only the platform link identifies a sales order.
           'remark': flow.remark, 'order_no': flow.platform_order_no or None,
           'related_order_no': flow.related_order_no,
           'suggested_category': category or flow.reconciliation_type,
           'cost_status': cost_status or DEFAULT_COST,
           'evidence': evidence or [], 'owner': FLOW_OWNER,
           'policy': '保留已有有据预估，核清实际后冲抵；付款和业务账本不得重复计费'}
    return upsert(db, source_table='alipay_flows', source_pk=flow.id,
        exception_type=FLOW_TYPE,
        description=f'{flow.account}流水 #{flow.id}，金额 {flow.amount}：' + (reason or '用途或原订单归属待核'),
        action=FLOW_ACTION,
        context=ctx)


def register_pending(db, *, account='主力号'):
    reasons = {
        'pending_review': None,
        'service_pending': '上门服务待核。先核万师傅服务单、首装或维修及原订单成本。',
        'freight_review': '运费归属待核。核原运单、退返原因及已计成本，不能直接当客户退款。',
        'freight_topup': '物流充值待核。核实际运单消耗、退款与剩余余额，不能按充值额重复扣费。',
    }
    created = 0
    for flow in db.scalars(select(AlipayFlow).where(
            AlipayFlow.account == account, AlipayFlow.reconciliation_type.in_(list(reasons)),
            AlipayFlow.reconciliation_status.in_(['open', 'mismatched']))):
        # Do not replace richer one-off audited context with a generic scan.
        exists = db.scalar(select(DataException.id).where(
            DataException.source_table == 'alipay_flows',
            DataException.source_pk == str(flow.id), DataException.exception_type == FLOW_TYPE).limit(1))
        if not exists:
            reason = reasons[flow.reconciliation_type]
            _, new = flow_review(db, flow, reason=reason)
            created += int(new)
    db.flush()
    return created
