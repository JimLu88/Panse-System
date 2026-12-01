"""One auditable review item per payment; never posts a cost or sends messages."""
from sqlalchemy import select
from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.services import exception_service

FLOW_TYPE = 'finance_flow_review'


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
           'remark': flow.remark, 'order_no': flow.platform_order_no or flow.related_order_no,
           'suggested_category': category or flow.reconciliation_type,
           'cost_status': cost_status or '未完成成本归属核对；分类和异常记录本身不新增费用',
           'evidence': evidence or [], 'owner': '订单逐单核对',
           'policy': '保留已有有据预估，核清实际后冲抵；付款和业务账本不得重复计费'}
    return upsert(db, source_table='alipay_flows', source_pk=flow.id,
        exception_type=FLOW_TYPE,
        description=f'{flow.account}流水 #{flow.id}，金额 {flow.amount}：' + (reason or '用途或原订单归属待核'),
        action='逐笔核原购物/报销凭证、原订单及原已计成本；在飞书补实际用途、订单号、所属期间和凭证。核对费用只计一次后处理异常。',
        context=ctx)


def register_pending(db, *, account='主力号'):
    created = 0
    for flow in db.scalars(select(AlipayFlow).where(
            AlipayFlow.account == account, AlipayFlow.reconciliation_type == 'pending_review',
            AlipayFlow.reconciliation_status.in_(['open', 'mismatched']))):
        # Do not replace richer one-off audited context with a generic scan.
        exists = db.scalar(select(DataException.id).where(
            DataException.source_table == 'alipay_flows',
            DataException.source_pk == str(flow.id), DataException.exception_type == FLOW_TYPE).limit(1))
        if not exists:
            _, new = flow_review(db, flow)
            created += int(new)
    db.flush()
    return created
