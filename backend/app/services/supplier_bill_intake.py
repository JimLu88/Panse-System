"""Archive and reconcile evidence without posting purchases, expenses or payments."""
from __future__ import annotations

import copy
import hashlib
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from itertools import combinations
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from app.models.base import Base
from app.models.finance import AlipayFlow
from app.models.order import PurchaseFile
from app.models.supplier import Supplier
from app.models.supplier_bill import SupplierBill, SupplierBillAttachment, SupplierBillEvent, SupplierBillPayment

CENT = Decimal('0.01')
FORBIDDEN_TYPES = {'opening', 'opening_balance', 'internal_transfer', 'transfer_internal', 'refund', 'investment', 'wealth_management'}


def money(value):
    if value is None or value == '':
        return None
    try:
        n = Decimal(str(value))
        if not n.is_finite() or abs(n) >= Decimal('1000000000000'):
            raise ValueError()
        return n.quantize(CENT, rounding=ROUND_HALF_UP)
    except (ValueError, InvalidOperation):
        raise HTTPException(422, '金额必须是有效数字')


def lock(db: Session):
    # One short transaction lock across all archives prevents cross-bill over-allocation.
    if db.bind.dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(8200, 163)'))


def get_bill(db, bill_id, revision=None):
    if revision is not None:
        lock(db)
    bill = db.get(SupplierBill, bill_id, populate_existing=True)
    if not bill:
        raise HTTPException(404, '账单档案不存在')
    if revision is not None and bill.revision != revision:
        raise HTTPException(409, '同事已修改这份档案，请刷新后再保存')
    return bill


def event(db, bill, actor, action, payload):
    db.add(SupplierBillEvent(id=uuid4().hex, bill_id=bill.id, revision=bill.revision,
                            actor=actor, action=action, payload=copy.deepcopy(payload)))


def change(db, bill, actor, action, payload):
    bill.revision += 1
    event(db, bill, actor, action, payload)
    db.flush()


def create(db, actor):
    bill = SupplierBill(id=uuid4().hex, revision=1, created_by=actor, data={
        'supplier_id': None, 'supplier_name': '', 'bill_no': '', 'expense_from': '', 'expense_to': '',
        'period_basis': '', 'total_amount': None, 'freight': '0.00', 'lines': [],
        'note': '', 'unpaid_reason': '', 'reviewed': False,
    })
    db.add(bill)
    db.flush()
    event(db, bill, actor, 'created', bill.data)
    return bill


def flow_snapshot(flow):
    dt = flow.transaction_time
    # Imported naive times are already local Shanghai business times.
    local = dt.astimezone(ZoneInfo('Asia/Shanghai')) if dt and dt.tzinfo else dt
    return dict(id=flow.id, account=flow.account, transaction_no=flow.transaction_no,
                transaction_time=dt.isoformat() if dt else None, payment_month=local.strftime('%Y-%m') if local else None,
                transaction_type=flow.transaction_type, counterparty=flow.counterparty,
                counterparty_account=flow.counterparty_account, amount=str(money(flow.amount)),
                balance=str(money(flow.balance)) if flow.balance is not None else None,
                related_order_no=flow.related_order_no, platform_order_no=flow.platform_order_no,
                reconciliation_type=flow.reconciliation_type, reconciliation_status=flow.reconciliation_status,
                remark=flow.remark)


def bill_context(bill):
    value = {k: bill.data.get(k) for k in ('supplier_id', 'supplier_name', 'bill_no', 'expense_from', 'expense_to', 'total_amount')}
    value['total_amount'] = str(money(value['total_amount']))
    return value


def possible_refunds(db, flows):
    """Surface returned payments; matching a supplier alone does not establish a refund."""
    if not flows:
        return []
    numbers = {f.transaction_no for f in flows if f.transaction_no}
    orders = {f.platform_order_no for f in flows if f.platform_order_no}
    parties = {f.counterparty for f in flows if f.counterparty}
    refund_word = or_(AlipayFlow.transaction_type.ilike('%退款%'), AlipayFlow.remark.ilike('%退款%'),
                      AlipayFlow.reconciliation_type.ilike('%refund%'))
    q = select(AlipayFlow).where(AlipayFlow.amount > 0, or_(
        AlipayFlow.transaction_no.in_(numbers), AlipayFlow.platform_order_no.in_(orders),
        and_(AlipayFlow.counterparty.in_(parties), refund_word)))
    result = []
    for row in db.scalars(q.limit(501)):
        words = f'{row.transaction_type or ""} {row.remark or ""} {row.reconciliation_type or ""}'.lower()
        if row.transaction_no in numbers or row.platform_order_no in orders or '退款' in words or 'refund' in words:
            result.append(flow_snapshot(row))
    return sorted(result, key=lambda row: row['id'])


def snapshot_hash(snapshot):
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def unresolved_refunds(db, bill, flows):
    from app.models.supplier_bill import SupplierBillEvent
    reviews = db.scalars(select(SupplierBillEvent).where(SupplierBillEvent.bill_id == bill.id,
                                                         SupplierBillEvent.action == 'unrelated_refund')).all()
    confirmed = {(e.payload['flow_id'], e.payload['snapshot_hash']) for e in reviews}
    return [r for r in possible_refunds(db, flows) if (r['id'], snapshot_hash(r)) not in confirmed]


def eligible(flow):
    if not flow or flow.amount >= 0 or not flow.transaction_time:
        return False
    if flow.reconciliation_type in FORBIDDEN_TYPES or flow.reconciliation_status in ('ignored', 'opening_balance'):
        return False
    words = ' '.join(str(v or '') for v in (flow.transaction_type, flow.reconciliation_type, flow.remark))
    return not any(x in words.lower() for x in ('内部划账', '内部转账', '期初', '理财', '退款', 'refund', 'internal_transfer'))


def reference_map(db, flows):
    refs = {f.id: [] for f in flows}
    if not flows:
        return refs
    by_id = {f.id: f for f in flows}
    by_no = {}
    for flow in flows:
        by_no.setdefault(flow.transaction_no, []).append(flow.id)
    # Existing ledger references are evidence, not a second payment allocation.
    # Preserve the table/row identity even when old records only have a transaction number.
    for table in Base.metadata.sorted_tables:
        if table.name.startswith('supplier_bill_') or 'id' not in table.c:
            continue
        if 'alipay_flow_id' in table.c:
            for row in db.execute(select(table.c.id, table.c.alipay_flow_id).where(table.c.alipay_flow_id.in_(by_id))):
                refs[row[1]].append({'table': table.name, 'id': str(row[0])})
        if 'alipay_flow_no' in table.c:
            for row in db.execute(select(table.c.id, table.c.alipay_flow_no).where(table.c.alipay_flow_no.in_(by_no))):
                for flow_id in by_no[row[1]]:
                    refs[flow_id].append({'table': table.name, 'id': str(row[0])})
    for flow in flows:
        if flow.related_order_no:
            refs[flow.id].append({'table': '原关联订单', 'id': flow.related_order_no})
        if flow.reconciliation_status == 'matched':
            refs[flow.id].append({'table': '原流水已核销', 'id': str(flow.id)})
    return {flow_id: sorted(rows, key=lambda row: (row['table'], row['id'])) for flow_id, rows in refs.items()}


def old_references(db, flow):
    return reference_map(db, [flow])[flow.id]


def allocated(db, flow_id, exclude_bill=None):
    q = select(func.coalesce(func.sum(SupplierBillPayment.amount), 0)).where(SupplierBillPayment.flow_id == flow_id)
    if exclude_bill:
        q = q.where(SupplierBillPayment.bill_id != exclude_bill)
    return Decimal(db.scalar(q) or 0)


def identities(db, bill):
    supplier = db.get(Supplier, bill.data.get('supplier_id')) if bill.data.get('supplier_id') else None
    names = {str(bill.data.get('supplier_name') or '').strip()}
    if supplier:
        names.add(supplier.name.strip())
        names.update(str(x).strip() for x in (supplier.alipay_counterparty_keywords or []) if isinstance(x, str))
    # A masked nickname is not a unique identity, even when it equals the supplier alias.
    names = {n for n in names if len(n) >= 2 and not any(x in n for x in ('*', '某', '付款', '转账'))}
    return names, supplier.alipay_account if supplier else None


def ambiguous_identity(db, bill):
    names, _ = identities(db, bill)
    owners = {}
    for supplier in db.scalars(select(Supplier)):
        for alias in {supplier.name, *(str(x) for x in (supplier.alipay_counterparty_keywords or []) if isinstance(x, str))}:
            owners.setdefault(alias.strip(), set()).add(supplier.id)
    return any(len(owners.get(name, set())) > 1 for name in names)


def candidates(db, bill, transaction_no=None):
    names, account = identities(db, bill)
    if not names and not transaction_no:
        return [], False
    q = select(AlipayFlow).where(AlipayFlow.amount < 0)
    if transaction_no:
        q = q.where(AlipayFlow.transaction_no == transaction_no)
    else:
        q = q.where(AlipayFlow.counterparty.in_(names))
        if account:
            q = q.where(AlipayFlow.account == account)
    rows = db.scalars(q.order_by(AlipayFlow.transaction_time.desc(), AlipayFlow.id.desc()).limit(201)).all()
    overflow = len(rows) > 200
    references = reference_map(db, rows[:200])
    allocations = dict(db.execute(select(SupplierBillPayment.flow_id, func.sum(SupplierBillPayment.amount)).where(
        SupplierBillPayment.flow_id.in_([f.id for f in rows[:200]]), SupplierBillPayment.bill_id != bill.id
    ).group_by(SupplierBillPayment.flow_id)).all())
    result = []
    for flow in rows[:200]:
        if not eligible(flow):
            continue
        remaining = -flow.amount - Decimal(allocations.get(flow.id, 0))
        result.append(dict(**flow_snapshot(flow), available=str(max(remaining, 0)),
                           identity_match=flow.counterparty in names and (not account or flow.account == account),
                           existing_references=references[flow.id]))
    return result, overflow


def save_payments(db, bill, allocations, actor, basis):
    lock(db)
    if not basis.strip():
        raise HTTPException(422, '请写明付款对应依据')
    seen = set()
    prepared = []
    for item in allocations:
        flow_id = item['flow_id']
        if flow_id in seen:
            raise HTTPException(422, '同一流水不能重复选择')
        seen.add(flow_id)
        flow = db.get(AlipayFlow, flow_id, populate_existing=True)
        amount = money(item['amount'])
        if not eligible(flow) or amount is None or amount <= 0:
            raise HTTPException(422, '只能对应有真实日期的有效支出，分配金额须大于零')
        if amount + allocated(db, flow_id, bill.id) > -flow.amount:
            raise HTTPException(409, '这笔付款已被其他档案分配，或本次金额超过实际支出')
        prepared.append((flow, amount))
    total = money(bill.data.get('total_amount'))
    if total is None or sum((x[1] for x in prepared), Decimal(0)) > total:
        raise HTTPException(422, '付款分配超过账单总额，或账单总额尚未确认')
    old = db.scalars(select(SupplierBillPayment).where(SupplierBillPayment.bill_id == bill.id)).all()
    old_values = [{'flow_id': x.flow_id, 'amount': str(x.amount), 'snapshot': x.snapshot, 'basis': x.basis} for x in old]
    for x in old:
        db.delete(x)
    db.flush()
    new_values = []
    for flow, amount in prepared:
        snap = dict(flow_snapshot(flow), bill_context=bill_context(bill))
        db.add(SupplierBillPayment(id=uuid4().hex, bill_id=bill.id, flow_id=flow.id,
                                  amount=amount, snapshot=snap, basis=basis))
        new_values.append({'flow_id': flow.id, 'amount': str(amount), 'snapshot': snap, 'basis': basis})
    change(db, bill, actor, 'payment_links', {'before': old_values, 'after': new_values})


WORKFLOW_VERSION = 'supplier-bill-v2-20261204'


def duplicate_bill(db, bill):
    """A different scan must not create another archive for the same numbered bill."""
    normalize = lambda value: str(value or '').strip().lower()
    name, number = normalize(bill.data.get('supplier_name')), normalize(bill.data.get('bill_no'))
    if not name or not number:
        return None
    same_supplier = func.lower(func.trim(SupplierBill.data['supplier_name'].as_string())) == name
    if bill.data.get('supplier_id'):
        same_supplier = or_(same_supplier, SupplierBill.data['supplier_id'].as_integer() == bill.data['supplier_id'])
    return db.scalar(select(SupplierBill.id).where(SupplierBill.id != bill.id, same_supplier,
                     func.lower(func.trim(SupplierBill.data['bill_no'].as_string())) == number).limit(1))


def assert_unique_bill(db, bill):
    duplicate = duplicate_bill(db, bill)
    if duplicate:
        raise HTTPException(409, {'message': '同一供应商的这张编号账单已有档案，请继续原档案', 'bill_id': duplicate})


def auto_match(db, bill, actor):
    result = _auto_match(db, bill, actor)
    change(db, bill, actor, 'auto_checked', {'result': result, 'context': bill_context(bill), 'rules': WORKFLOW_VERSION})
    return result


def _auto_match(db, bill, actor):
    """Only a unique complete combination of unused exact-identity payments is automatic."""
    lock(db)
    existing = db.scalars(select(SupplierBillPayment).where(SupplierBillPayment.bill_id == bill.id)).all()
    if existing:
        # Filling the previously unknown expense period must not create redundant confirmation work.
        context = bill_context(bill)
        can_refresh = True
        changed = False
        for payment in existing:
            flow = db.get(AlipayFlow, payment.flow_id, populate_existing=True)
            previous = payment.snapshot.get('bill_context', {})
            changed |= previous != context
            same_identity = all(previous.get(k) == context.get(k) for k in ('supplier_id', 'supplier_name', 'bill_no', 'total_amount'))
            only_fill_period = all(not previous.get(k) or previous.get(k) == context.get(k) for k in ('expense_from', 'expense_to'))
            same_flow = bool(flow and eligible(flow) and {k:v for k,v in payment.snapshot.items() if k != 'bill_context'} == flow_snapshot(flow))
            can_refresh &= same_identity and only_fill_period and same_flow
        if changed and can_refresh:
            save_payments(db, bill, [{'flow_id':p.flow_id, 'amount':str(p.amount)} for p in existing], actor,
                          '补齐原未知费用账期；原付款身份和金额未变，沿用已对应付款')
            return '费用月份已补齐，原付款对应已保留'
        return '已保留原付款对应；如需改动，请明确重新选择'
    target = money(bill.data.get('total_amount'))
    if not target or target <= 0:
        return '请先补齐账单总额'
    if ambiguous_identity(db, bill):
        return '这个收款名称被多个供应商使用，请同事确认精确付款流水'
    rows, overflow = candidates(db, bill)
    # Cross-month is allowed. Existing order/ledger ownership must be reviewed before linking.
    usable = [x for x in rows if x['identity_match'] and not x['existing_references']
              and Decimal(x['available']) == -Decimal(x['amount']) and Decimal(x['available']) > 0]
    if overflow or len(usable) > 16:
        return '同一收款方付款较多，请提供流水号以缩小范围'
    if unresolved_refunds(db, bill, [db.get(AlipayFlow, r['id']) for r in usable]):
        return '存在同流水或供应商退款记录，请先核对退款属于哪批账单'
    solutions = []
    for size in range(1, len(usable) + 1):
        for group in combinations(usable, size):
            if sum((Decimal(x['available']) for x in group), Decimal(0)) == target:
                solutions.append(group)
                if len(solutions) > 1:
                    return '有多种付款组合对得上，请同事确认对应流水'
    if len(solutions) != 1:
        return '未找到唯一付款对应；请补付款流水号，或说明尚未付款'
    save_payments(db, bill, [{'flow_id': x['id'], 'amount': x['available']} for x in solutions[0]], actor,
                  '自动：收款方精确一致、未占用付款、金额组合唯一；跨月按实际付款日记录')
    return '已自动对应付款（不新增费用）'


def detail(db, bill, include_history=False):
    data = copy.deepcopy(bill.data)
    questions = []
    def ask(field, message):
        questions.append({'field': field, 'message': message})
    if not str(data.get('supplier_name') or '').strip():
        ask('supplier_name', '这批账单是哪家供应商的？')
    if not data.get('expense_from') or not data.get('expense_to') or not str(data.get('period_basis') or '').strip():
        ask('expense_from', '这些费用发生在哪个月（或哪几个月）？请确认账期，不能用付款月份代替。')
    total = money(data.get('total_amount'))
    if total is None or total <= 0:
        ask('total_amount', '这批账单合计应付多少钱？')
    lines = data.get('lines') or []
    if not lines:
        ask('lines', '请上传并识别账单明细，或由同事 Codex 回填识别结果。')
    line_total = Decimal(0)
    complete = True
    for index, row in enumerate(lines):
        amount, qty, unit_price = money(row.get('amount')), row.get('qty'), row.get('unit_price')
        if not row.get('item_name') or amount is None:
            ask(f'lines.{index}', f'第 {index + 1} 行名称或金额不清，请核实。')
            complete = False
        else:
            line_total += amount
        if qty is not None and qty != '' and unit_price is not None and unit_price != '' and amount is not None:
            expected = money(Decimal(str(qty)) * Decimal(str(unit_price)))
            if expected != amount:
                ask(f'lines.{index}', f'第 {index + 1} 行数量×单价为 {expected} 元，与金额 {amount} 元不符。')
        if row.get('uncertainty'):
            ask(f'lines.{index}', f'第 {index + 1} 行：{row["uncertainty"]}')
    freight = money(data.get('freight')) or Decimal(0)
    if complete and lines and total is not None and line_total + freight != total:
        ask('total_amount', f'明细加运费 {line_total + freight} 元，与账单合计 {total} 元不一致。')
    if duplicate_bill(db, bill):
        ask('bill_no', '同一供应商和账单编号已有档案，请继续原档案。')
    evidence = db.scalars(select(SupplierBillEvent).where(SupplierBillEvent.bill_id == bill.id,
                         SupplierBillEvent.action.in_(['ocr_applied', 'original_reviewed']))).all()
    processed = {(e.payload.get('attachment_id'), e.payload.get('source_hash'), e.payload.get('recognition_hash')) for e in evidence}
    attachments = []
    for a in db.scalars(select(SupplierBillAttachment).where(SupplierBillAttachment.bill_id == bill.id).order_by(SupplierBillAttachment.position)):
        pf = db.get(PurchaseFile, a.source_file_id)
        attachments.append(dict(id=a.id, source_file_id=a.source_file_id, name=pf.original_name,
                                mime=pf.mime_type, sha256=a.sha256, ocr_state=a.ocr_state, ocr_result=a.ocr_result))
        handled = (a.id, a.sha256, snapshot_hash(a.ocr_result)) in processed
        attachments[-1]['processed'] = handled and a.ocr_state != 'running'
        if not attachments[-1]['processed']:
            ask('attachments', f'原件“{pf.original_name}”尚未完成处理：先识别并加入明细；不能识别时逐张读图回填并记录依据。')
    if not attachments:
        ask('attachments', '请上传这批账单原件（支持多张），或关联已存原图。')
    payments = []
    valid_paid = Decimal(0)
    for p in db.scalars(select(SupplierBillPayment).where(SupplierBillPayment.bill_id == bill.id).order_by(SupplierBillPayment.flow_id)):
        flow = db.get(AlipayFlow, p.flow_id)
        valid = bool(flow and eligible(flow) and dict(flow_snapshot(flow), bill_context=bill_context(bill)) == p.snapshot
                     and allocated(db, p.flow_id) <= -flow.amount)
        if valid:
            valid_paid += p.amount
        else:
            ask('payments', f'流水 {p.snapshot.get("transaction_no")} 已发生变化，请重新核对。')
        payments.append(dict(flow_id=p.flow_id, amount=str(p.amount), snapshot=p.snapshot, valid=valid, basis=p.basis,
                             existing_references=old_references(db, flow) if flow else []))
    refunds = unresolved_refunds(db, bill, [db.get(AlipayFlow, p['flow_id']) for p in payments if db.get(AlipayFlow, p['flow_id'])])
    if refunds:
        ask('payments', '发现可能相关的退回款，请核实退回款属于哪批账单；不能把退款前付款认作已全部结清。')
    if total is not None and valid_paid < total and not str(data.get('unpaid_reason') or '').strip():
        ask('payments', f'尚有 {total - valid_paid} 元没有对应到付款，请确认流水或说明尚未付款。')
    if total is not None and valid_paid > total:
        ask('payments', '对应付款大于账单金额，请重新核对。')
    if not data.get('reviewed'):
        ask('reviewed', '请对照原图确认识别明细；只补看不清的内容。')
    result = dict(id=bill.id, revision=bill.revision, data=data, attachments=attachments, payments=payments,
                  paid_amount=str(valid_paid), payment_months=sorted({p['snapshot']['payment_month'] for p in payments if p['valid']}),
                  questions=questions, possible_refunds=refunds, status='待补资料' if questions else '待完成确认',
                  posting_status='仅存档和核对；没有新增成本', created_by=bill.created_by,
                  created_at=bill.created_at.isoformat() if bill.created_at else None)
    signature = snapshot_hash({'rules': WORKFLOW_VERSION, 'data': data, 'attachments': attachments,
                               'payments': payments, 'refunds': refunds})
    receipt = db.scalar(select(SupplierBillEvent).where(SupplierBillEvent.bill_id == bill.id,
                        SupplierBillEvent.action == 'completed', SupplierBillEvent.revision == bill.revision))
    completed = bool(not questions and receipt and receipt.payload.get('signature') == signature)
    result.update(workflow_version=WORKFLOW_VERSION, completion_valid=completed, evidence_signature=signature,
                  unpaid_amount=str(max(Decimal(0), total - valid_paid)) if total is not None else None,
                  next_step=questions[0]['message'] if questions else ('已完成预处理' if completed else '点击“完成预处理”，由后台核验并存档'))
    if completed:
        result['status'] = '预处理已核'
    if include_history:
        result['history'] = [dict(revision=e.revision, actor=e.actor, action=e.action, payload=e.payload,
                                  at=e.created_at.isoformat()) for e in db.scalars(select(SupplierBillEvent).where(
                                      SupplierBillEvent.bill_id == bill.id).order_by(SupplierBillEvent.revision, SupplierBillEvent.created_at, SupplierBillEvent.id))]
    return result


def complete(db, bill, actor):
    """Only this transition can complete a batch; caller-provided status is never trusted."""
    from app.services import purchase_storage
    lock(db)
    # Check actual stored bytes, including idempotent retries of completion.
    for a in db.scalars(select(SupplierBillAttachment).where(SupplierBillAttachment.bill_id == bill.id)):
        pf = db.get(PurchaseFile, a.source_file_id)
        try:
            raw = purchase_storage.read(pf.file_path)
        except (OSError, AttributeError):
            raise HTTPException(409, '原件无法读取，请修复原件存储后再完成')
        if hashlib.sha256(raw).hexdigest() != a.sha256:
            raise HTTPException(409, '原件内容变化，不能完成预处理')
    view = detail(db, bill)
    if view['completion_valid']:
        return view
    auto_match(db, bill, actor)  # API callers cannot skip the automatic check.
    view = detail(db, bill)
    if view['questions']:
        # Preserve automatic results and concrete questions; never mark an incomplete batch complete.
        return view
    change(db, bill, actor, 'completed', {'rules': WORKFLOW_VERSION, 'signature': view['evidence_signature'],
           'expense_from': bill.data['expense_from'], 'expense_to': bill.data['expense_to'],
           'payment_months': view['payment_months'], 'paid_amount': view['paid_amount'],
           'unpaid_amount': view['unpaid_amount'], 'unpaid_reason': bill.data.get('unpaid_reason'),
           'posting': '仅预处理，不新增费用'})
    return detail(db, bill, True)


def snapshot_completed_monthly_bills(db: Session) -> list[dict]:
    """Read-only export of completed supplier bill archives for unified shadow finance."""
    from app.services.supplier_bill_ocr import infer_cost_component
    rows = db.scalars(select(SupplierBill).order_by(SupplierBill.id)).all()
    exported: list[dict] = []
    for bill in rows:
        view = detail(db, bill, include_history=False)
        if not view.get('completion_valid'):
            continue
        data = view.get('data') or {}
        exp_from = str(data.get('expense_from') or '').strip()
        exp_to = str(data.get('expense_to') or '').strip()
        if not exp_from or not exp_to or exp_from > exp_to:
            continue
        comp = str(data.get('cost_component') or '').strip()
        if not comp:
            comp = infer_cost_component(data.get('supplier_name'), data.get('lines'), data.get('note'))
        valid_payments = [
            {
                'flow_id': int(p['flow_id']),
                'amount': str(p['amount']),
                'transaction_no': str((p.get('snapshot') or {}).get('transaction_no') or ''),
                'payment_month': str((p.get('snapshot') or {}).get('payment_month') or ''),
            }
            for p in (view.get('payments') or [])
            if p.get('valid')
        ]
        exported.append({
            'bill_id': bill.id,
            'revision': bill.revision,
            'evidence_signature': view.get('evidence_signature'),
            'supplier_id': data.get('supplier_id'),
            'supplier_name': str(data.get('supplier_name') or ''),
            'bill_no': str(data.get('bill_no') or ''),
            'expense_from': exp_from,
            'expense_to': exp_to,
            'period_basis': str(data.get('period_basis') or ''),
            'cost_component': comp,
            'total_amount': str(data.get('total_amount') or '0'),
            'paid_amount': str(view.get('paid_amount') or '0'),
            'unpaid_amount': str(view.get('unpaid_amount') or '0'),
            'payments': valid_payments,
        })
    return exported
