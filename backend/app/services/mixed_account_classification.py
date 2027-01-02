"""Mixed payment accounts: a purpose label is not a second expense posting."""
from decimal import Decimal
import re

from sqlalchemy import select
from app.models.finance import AlipayFlow


LABELS = {
    'ai_software': 'AI与软件', 'rent': '房租', 'sample_development': '样品开发',
    'freight_review': '运费归属待核', 'freight_topup': '物流充值待核',
    'install': '安装', 'service_pending': '上门服务待核', 'aftersales': '售后',
    'tax': '税费', 'deposit': '往来款/押金', 'pending_review': '待核实',
    'packing': '打包费', 'promotion': '营销推广', 'salary': '人员费用',
    'boguan_payment': '博冠货款', 'refund': '退款', 'parts': '配件采购',
}


def paired_transfer(db, flow):
    """Require both imported sides; a familiar person's name is not proof."""
    if not flow.transaction_no or not flow.amount:
        return False
    rows = db.scalars(select(AlipayFlow).where(
        AlipayFlow.transaction_no == flow.transaction_no,
        AlipayFlow.account != flow.account,
        AlipayFlow.amount == -flow.amount,
    )).all()
    mobile = flow.amount < 0 and flow.transaction_type == '手机账单支出'
    if mobile and len(rows) == 1 and db.scalar(select(AlipayFlow.id).where(
            AlipayFlow.transaction_no == flow.transaction_no,
            AlipayFlow.id.notin_([flow.id, rows[0].id]))) is not None:
        return False
    if mobile and len(rows) == 2:
        # One balance export and one wallet export can describe a single credit.
        # Use the same evidence as the shadow ledger and never edit the credits.
        from datetime import datetime, timezone, timedelta
        from app.services import account_registry_service as registry
        from app.services.unified_finance_source import transfer_pairs

        if (flow.reconciliation_type not in (None, 'boguan_payment', 'internal_transfer')
                or flow.platform_order_no or flow.related_order_no or flow.balance is not None
                or not registry.roles_of(db, flow.account) or not flow.transaction_no.strip()
                or not registry.has_role(db, rows[0].account, 'internal')
                or any(r.related_order_no or r.reconciliation_status != 'open' for r in rows)
                or db.scalar(select(AlipayFlow.id).where(
                    AlipayFlow.transaction_no == flow.transaction_no,
                    AlipayFlow.id.notin_([flow.id, rows[0].id, rows[1].id]))) is not None):
            return False
        local = timezone(timedelta(hours=8))
        data = []
        for item in (flow, *rows):
            stamp = item.transaction_time
            if not isinstance(stamp, datetime):
                return False
            if stamp.tzinfo:
                stamp = stamp.astimezone(local).replace(tzinfo=None)
            data.append({**{k: getattr(item, k) for k in (
                'id', 'transaction_no', 'transaction_type', 'account', 'balance', 'amount',
                'reconciliation_type', 'platform_order_no')}, 'time': stamp.isoformat()})
        mirrors, _ = transfer_pairs(data, datetime.now(local).date().isoformat(),
                                    lambda x: x['time'], {}, {}, lambda *args, **kwargs: None)
        return len(mirrors) == 1 and (set(mirrors) | set(mirrors.values())) == {r.id for r in rows}
    if len(rows) != 1:
        return False
    # Both sides must be unique; two debits cannot share one credit.
    own = db.scalars(select(AlipayFlow.id).where(
        AlipayFlow.transaction_no == flow.transaction_no,
        AlipayFlow.account != rows[0].account,
        AlipayFlow.amount == flow.amount,
    )).all()
    return len(own) == 1 and own[0] == flow.id


def purpose(flow):
    """Explicit purpose only. Never infer purchase purpose from a person's name."""
    amount = Decimal(str(flow.amount or 0))
    remark = (flow.remark or '').strip()
    if amount >= 0:
        if remark.startswith('退款-'):
            return 'refund_in'
        return None
    # Software product named 退款易 is not a refund.
    if re.search(r'退款易|AI费用|AI费|AI订阅|人工智能|软件费|软件订阅|软件购买|ChatGPT|Claude|OpenAI|Cursor', remark, re.I):
        return 'ai_software'
    if re.search(r'押金|保证金', remark):
        return 'deposit'
    if re.search(r'工资|薪资|人员外包', remark):
        return 'salary'
    if re.search(r'房租|租金', remark):
        return 'rent'
    if re.search(r'样品|打样|开发费', remark) and not re.search(r'退款|退回|售后|维修', remark):
        return 'sample_development'
    if re.search(r'税款|缴税|税费|税收', remark):
        return 'tax'
    if re.search(r'推广|直通车|万相台|钻展', remark):
        return 'promotion'
    if re.search(r'打包费|包装费|木架费', remark):
        return 'packing'
    return None


def classify(db, flow):
    from app.services import customer_refund_remark, smart_matching_service as sm
    if paired_transfer(db, flow):
        return 'internal_transfer'
    target = customer_refund_remark.freight_review(flow) or purpose(flow)
    if target:
        return target
    if Decimal(str(flow.amount or 0)) < 0:
        refund = customer_refund_remark.expense_category(flow)
        if refund:
            return refund
        remark = flow.remark or ''
        if sm._matches(remark, sm.AFTERSALES_KEYS):
            return 'aftersales'
        if sm._matches(remark, sm.REFUND_KEYS):
            return 'refund'
        if re.search(r'二次上门|返修|修复', remark):
            return 'aftersales'
        if re.search(r'客户返款|客户返费|女士返款|退差价', remark):
            return 'refund'
        if sm.is_service_payment(flow):
            return 'service_pending'
        from app.services.accessory_capture_service import board_purchase_with_freight
        if board_purchase_with_freight(remark) and not sm._matches(flow.counterparty or "", sm.LOGISTICS_KEYS):
            return None  # Keep the complete payment for the purchase router.
        desc = ' '.join((remark, flow.counterparty or ''))
        if sm._matches(desc, sm.LOGISTICS_KEYS) or re.search(r'运费|安装费|送装|送货费|闪装家居|货拉拉', desc):
            return 'logistics'
        if re.search(r'\d+[.月]\d+[-－]b流水', remark, re.I):
            return 'refill_compensation'  # Historical cash ledger only; no transaction execution.
        if re.search(r'铝槽|多层板|金属腿|插座|海洋板|钢板|金属板', remark):
            return None
        if sm._is_parts_flow(flow):
            return None  # Existing purchase router owns materials and order allocation.
        if re.search(r'货款', remark) or '博冠' in (flow.counterparty or ''):
            return 'boguan_payment'
    return 'pending_review'


def reclassify(db, *, account='主力号', apply=False):
    """Audited correction, never overwriting human decisions or business owners."""
    from app.services import field_change_service, expense_flow_match_service
    from app.models.aftersales_payment import AfterSalesPaymentLink
    from app.models.finance import PackingPaymentAllocation, RefillRecord
    from app.models.factory_settlement import FactorySettlementPayment
    locked = field_change_service.human_pks(db, table='alipay_flows', field='reconciliation_type')
    referenced = expense_flow_match_service._referenced_flow_nos(db)
    for model in (RefillRecord, FactorySettlementPayment):
        referenced.update(no for no in db.scalars(select(model.alipay_flow_no)) if no)
    managed = set(db.scalars(select(AfterSalesPaymentLink.alipay_flow_id)))
    managed.update(db.scalars(select(PackingPaymentAllocation.alipay_flow_id)))
    changes, protected = [], []
    for flow in db.scalars(select(AlipayFlow).where(AlipayFlow.account == account)):
        if (str(flow.id) in locked or flow.id in managed or flow.transaction_no in referenced
                or flow.reconciliation_status not in {'open', 'mismatched'}):
            protected.append(flow.id)
            continue
        if flow.reconciliation_type not in {None, 'boguan_payment', 'customer_payment', 'internal_transfer', 'other', 'refund'}:
            continue
        target = classify(db, flow)
        if target in {'service_pending', 'freight_review', 'freight_topup'} and flow.reconciliation_type:
            continue  # Payee alone cannot replace an existing classification.
        if target == flow.reconciliation_type:
            continue
        changes.append({'id': flow.id, 'old': flow.reconciliation_type, 'new': target,
                        'amount': str(flow.amount), 'transaction_no': flow.transaction_no})
        if apply:
            field_change_service.record(db, table='alipay_flows', pk=flow.id,
                field='reconciliation_type', old=flow.reconciliation_type, new=target,
                actor='财务分类修复20261202', source='import',
                row_label=flow.transaction_no, field_label='核销类型')
            flow.reconciliation_type = target
    if apply:
        db.flush()
    return {'changes': changes, 'protected_ids': protected, 'applied': apply}
