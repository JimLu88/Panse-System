"""Read existing historical expense records; never create or execute trades.

Principal is excluded from sales. Saved expense details feed the SAME component
ledger as ordinary costs; payments only clear those components. A saved total
is not an additional expense, and an absent detail is not evidence of zero.
"""
from collections import Counter, defaultdict
import re

from app.services.unified_finance_pricing import money_cents


def amount(value):
    try:
        result = money_cents(value)
    except (ValueError, TypeError):
        return None
    return result if type(result) is int and result >= 0 else None


def store_label(row):
    # Only strip the structured date amendment retained by the legacy import.
    return re.sub(r' \(原支付时间\d{1,2}-\d{1,2}, 随[^,()]{1,10}\d{1,2}\.\d{1,2}批转账, \d{4}-\d\d-\d\d裁定改期\)$',
                  '', str(row.get('remark') or '').strip())


def other_store_shares(n, eligible, groups, payments, fees, fee_conflicts):
    # Old frozen batches have no store parameter. Never infer a store from
    # the absence of a sales order, an amount, a person's name or a substring.
    names = set((n.master or {}).get('external_store_names', []))
    if not names:
        return set()
    counts = Counter(str(r.get('transaction_no') or '') for r in n.tables.get('alipay_flows', []))
    reserved_ids = {a['payment_id'] for a in n.n['allocations']}
    excluded = set()
    for number, rows in groups.items():
        external = [r for r in rows if store_label(r) in names]
        if not external:
            continue
        event = payments.get(number)
        safe = (event and counts[number] == 1 and len(n.flows_by_no[number]) == 1
                and event.get('source_category') == 'refill_transfer'
                and event['account_id'] == 'account:主力号'
                and event['id'] not in n.claimed_expense_flows
                and 'payment:' + event['id'] not in reserved_ids
                and all(r.get('order_no') and r['id'] in eligible
                        and not eligible[r['id']][1] and amount(r['commission'])
                        and str(r['order_no']) not in fees and str(r['order_no']) not in fee_conflicts
                        for r in external))
        if not safe:
            for r in external:
                n.gap('historical_store_scope_conflict', '其他店标识与本店订单或付款凭据不一致，原费用保留待核',
                      key=f'refill_records:{r["id"]}', month=n.month(r.get('refill_date')), blocking=True)
            continue
        shares = []
        for r in external:
            share = {'source_id': f'refill_records:{r["id"]}', 'store': store_label(r),
                     'commission_cents': amount(r['commission'])}
            shares.append(share)
            excluded.add(r['id'])
            n.n['manual_decisions'].append({**share, 'decision': 'other_store_history',
                'cash_event_id': event['id'], 'sales_order_created': False,
                'original_reference': r['order_no'], 'settlement_verified': False})
        event['historical_expense_original_category'] = event['source_category']
        event.update(kind='unclassified', source_category='historical_commission', other_store_shares=shares)
        n.claimed_expense_flows.add(event['id'])
    return excluded


def other_store_cents(event):
    shares = event.get('other_store_shares', [])
    if not shares:
        return 0
    seen = set()
    total = 0
    for share in shares:
        value = share.get('commission_cents')
        ref = share.get('source_id')
        if (type(value) is not int or value <= 0 or not ref or ref in seen
                or not share.get('store') or event.get('source_category') != 'historical_commission'):
            raise ValueError('其他店往来分项凭据无效或重复')
        seen.add(ref)
        total += value
    if total > -event['amount_cents']:
        raise ValueError('其他店往来超过实付')
    return total


def historical_cash_key(row):
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest([row.get(key) for key in (
        'id', 'transaction_no', 'account', 'transaction_type', 'reconciliation_type',
        'counterparty', 'remark', 'related_order_no')])


def capture_split_reviews(db):
    """Freeze only non-posting provenance. An edited/reopened review invalidates its proof."""
    from sqlalchemy import select
    from app.models.exception import DataException
    from app.models.supplier_bill import SupplierBillPayment
    from app.services.unified_finance_hash import canonical_digest
    records = db.scalars(select(DataException).where(
        DataException.source_table == 'alipay_flows', DataException.exception_type == 'finance_flow_review',
        DataException.resolved_by == '05_principal_evidence_1230', DataException.status == 'resolved',
        DataException.resolved_at.is_not(None))).all()
    if not records:
        return {}
    used = set(db.scalars(select(SupplierBillPayment.flow_id)))
    counts = Counter(x.source_pk for x in records)
    result = {}
    for row in records:
        g = row.context.get('principal_evidence_v1') if isinstance(row.context, dict) else None
        if (not isinstance(g, dict) or counts[row.source_pk] != 1 or str(g.get('id')) != row.source_pk
                or g.get('scope') != 'principal_purpose_only' or g.get('financial_posting') is not False
                or g.get('id') in used or g.get('commission_flow') in used):
            continue
        result[row.source_pk] = dict(review=canonical_digest(g), rows=canonical_digest(g.get('detail_rows')),
            source=g.get('source_sha256'), file=g.get('source_file_id'), day=g.get('day'),
            fee=g.get('commission_flow'), cents=g.get('principal_cents'))
    return result


def _split_members(n, proof, linked, fee_no):
    """All allocation rows must still exist, even if only some receipts can be cleared."""
    from app.services.unified_finance_hash import canonical_digest
    from app.services.unified_finance_pricing import iso_day
    members = proof['members']
    review = n.source.get('verified_historical_splits', {}).get(str(proof['principal']['flow_id']))
    expected = dict(review=proof['review'], rows=canonical_digest([m[:4] for m in members]),
                    source=proof['source_sha256'], file=proof['source_file_id'], day=proof['day'],
                    fee=proof['fee']['flow_id'], cents=proof['principal']['paid_cents'])
    files = [r for r in n.tables.get('imported_files', []) if r['id'] == expected['file']]
    if (review != expected or len(files) != 1 or files[0].get('file_hash') != expected['source']
            or not re.fullmatch('[0-9a-f]{64}', expected['source'])
            or len(members) != len(linked) or not linked):
        return
    by_id = {r['id']: r for r in linked}
    if len(by_id) != len(members) or set(by_id) != {m[0] for m in members}:
        return
    for rid, line, gross, fee, no in members:
        row = by_id[rid]
        if (any(type(v) is not int for v in (rid, line, gross, fee)) or line < 1 or gross < 0 or fee <= 0
                or not no or row.get('order_no') != no or row.get('alipay_flow_no') != fee_no
                or amount(row.get('order_amount')) != gross or amount(row.get('commission')) != fee
                or iso_day(row.get('refill_date')) != proof['day']):
            return
    if (sum(m[2] for m in members) != expected['cents']
            or sum(m[3] for m in members) != proof['fee']['paid_cents']
            or not all(line['record_id'] in by_id and by_id[line['record_id']]['order_no'] == line['order_no']
                       for line in proof['lines'])):
        return
    return linked


def _reviewed_groups(n):
    """Two original debits, explicit membership and one settled receipt per order.

    The signed source identifies the group. Never select by a similar amount,
    a payee name, or a calendar day. No order or transaction is created here.
    """
    from app.services.unified_finance_hash import canonical_digest
    from app.services.unified_finance_pricing import iso_day
    packet = n.source.get('cash_direction_evidence') or {}
    checks = packet.get('historical_groups', [])
    keys = set((n.master or {}).get('historical_split_keys', []))
    splits = [p for p in packet.get('historical_splits', []) if canonical_digest(p) in keys]
    if not checks and not splits:
        return
    if checks and packet.get('historical_digest') != canonical_digest(checks):
        raise ValueError('historical_group_digest')
    full = checks
    checks = full + splits
    members = [m for p in splits for m in p['members']]
    for keys in ([m[0] for m in members] + [v['record_id'] for p in full for v in p['lines']],
                 [m[4] for m in members] + [v['order_no'] for p in full for v in p['lines']],
                 [(p['source_sha256'], m[1]) for p in splits for m in p['members']],
                 [p[role]['flow_id'] for p in checks for role in ('principal','fee')],
                 [(p['document_sha256'], p[role]['source_line']) for p in checks for role in ('principal','fee')],
                 *([line[field] for p in checks for line in p['lines']]
                   for field in ('record_id','order_no','receipt_id','pay_no'))):
        if len(keys) != len(set(keys)):
            raise ValueError('historical_group_reused')

    tables = n.tables
    def index(table, key):
        result = defaultdict(list)
        for row in tables.get(table, []):
            result[row.get(key)].append(row)
        return result
    flows = index('alipay_flows','id')
    transactions = Counter(str(v.get('transaction_no') or '').split('_')[0]
                           for v in tables.get('alipay_flows', []))
    details = index('refill_records','order_no')
    referenced = index('refill_records','alipay_flow_no')
    orders = index('orders','order_no')
    settlements = index('order_settlements','order_no')
    pay_refs = index('order_settlements','pay_no')
    other_numbers, other_ids = set(), set()
    for key in ('daily_operations', 'part_purchases', 'after_sales', 'orders', 'outsourcing_expenses',
                'factory_settlement_payments', 'factory_orders', 'factory_reconciliations',
                'promotion_flows', 'delivery_notes', 'after_sales_payment_links', 'packing_payment_allocations'):
        for row in tables.get(key, []):
            if row.get('alipay_flow_no'):
                other_numbers.update(re.split(r'[;；,，\s]+', str(row['alipay_flow_no'])))
            if row.get('alipay_flow_id'):
                other_ids.add(row['alipay_flow_id'])
    other_ids.update(r.get('flow_id') for r in tables.get('supplier_bill_payments', []))
    other_numbers.update(r.get('pay_no') for r in tables.get('prepay_ledgers', []))
    candidates = defaultdict(list)
    for row in n.n['period_expense_candidates']:
        candidates[row.get('cash_event_id')].append(row)

    def wallet(entry):
        fid = entry['flow_id']
        key = f'alipay:{fid}'
        event = n.cash_by_id.get(key)
        if (not event or len(flows[fid]) != 1 or fid in other_ids
                or key in n.budget_cash_ids or event.get('transfer_id') or event.get('possible_transfer')
                or event.get('other_store_shares') or event.get('promotion_deposit')):
            return
        row = flows[fid][0]
        tx = row.get('transaction_no')
        if (not tx or transactions[tx] != 1 or tx in other_numbers or row.get('platform_order_no')
                or row.get('wallet_recipient_conflict') or not row.get('counterparty')
                or row.get('reconciliation_status') not in ('open','matched')
                or row.get('account') != '主力号' or event['account_id'] != 'account:主力号'
                or event.get('transaction_no') != tx or historical_cash_key(row) != entry.get('key')
                or entry.get('state') != '交易成功' or entry.get('direction') != '支出'
                or type(entry.get('source_line')) is not int or entry['source_line'] < 1
                or type(entry.get('paid_cents')) is not int or entry['paid_cents'] <= 0
                or event['amount_cents'] != -entry['paid_cents']
                or money_cents(row.get('amount')) != event['amount_cents']
                or event.get('date') != entry.get('paid_day') or not event.get('date')):
            return
        return row, event

    def operands(line, day):
        oid = line['order_no']
        if (not oid or len(orders[oid]) != 1 or len(details[oid]) != 1
                or type(line['gross_cents']) is not int or type(line['fee_cents']) is not int):
            return
        order, record = orders[oid][0], details[oid][0]
        gross, commission = amount(record.get('order_amount')), amount(record.get('commission'))
        if (not gross or not commission or record['id'] != line['record_id'] or order['id'] != line['order_id']
                or iso_day(record.get('refill_date')) != day or iso_day(order.get('order_date')) != day
                or order.get('status') != 'signed' or order.get('is_refill') is not True
                or order.get('platform') != '淘宝'
                or amount(order.get('paid_amount')) != gross or amount(order.get('refund_amount')) != 0
                or gross != line['gross_cents'] or commission != line['fee_cents']):
            return
        receipts = [r for r in settlements[oid] if r.get('entry_type') not in ('交易分账','扣款')]
        if len(receipts) != 1 or any(amount(v.get('income')) != 0 or not amount(v.get('expense'))
                                     for v in settlements[oid] if v.get('entry_type') in ('交易分账','扣款')):
            return
        sale = receipts[0]
        if ((sale.get('source'),sale.get('entry_type')) not in
                (('alipay','交易付款'),('agent','交易收款'),('wechat','交易收款'))
                or sale.get('id') != line['receipt_id'] or sale.get('pay_no') != line['pay_no']
                or not line['pay_no'] or len(pay_refs[line['pay_no']]) != 1
                or not day <= (iso_day(sale.get('settle_time')) or '') <= n.as_of
                or amount(sale.get('income')) != gross or amount(sale.get('expense')) != 0):
            return
        return record

    for pos, proof in enumerate(checks):
        partial = pos >= len(full)
        sha = proof['document_sha256']
        if (not re.fullmatch('[a-f0-9]{64}', sha)
                or packet.get('documents',{}).get(sha,{}).get('verified_original') is not True
                or not proof['lines'] or not iso_day(proof.get('day'))):
            continue
        principal, charge = wallet(proof['principal']), wallet(proof['fee'])
        if not principal or not charge:
            continue
        debit, cash = principal
        fee, paid = charge
        pending = candidates[paid['id']]
        if candidates[cash['id']] or len(pending) > 1:
            continue
        if pending:
            line = pending[0]
            if (line.get('deduplication_confirmed') is not False or line.get('category') != '历史佣金'
                    or line.get('source_id') != paid['source_id'] or line['id'] != 'cash-cost:'+str(fee['id'])
                    or sum(g['id']=='expense_allocation_required:'+paid['id'] for g in n.n['gaps']) != 1
                    or line.get('amount_cents') != -paid['amount_cents']
                    or line.get('treatment') != 'existing_cost_reserve_pending_allocation'):
                continue
        if (cash['date'] != paid['date'] or cash['date'] < proof['day']
                or debit['counterparty'] != fee['counterparty']
                or debit.get('reconciliation_type') not in ('refill_transfer','refill_compensation')
                or fee.get('reconciliation_type') not in ('refill_transfer','pending_review')
                or referenced[debit['transaction_no']] or cash['id'] in n.claimed_expense_flows
                or 'payment:'+cash['id'] in n.payment_ids):
            continue
        lines = proof['lines']
        records = [operands(line, proof['day']) for line in lines]
        if not all(records):
            continue
        fee_no = fee['transaction_no']
        linked = referenced[fee_no]
        recovered = sum(line['gross_cents'] for line in lines)
        if partial:
            if (not 0 < recovered < -cash['amount_cents'] or pending
                    or debit.get('reconciliation_type') != 'refill_compensation'
                    or fee.get('reconciliation_type') != 'refill_transfer'
                    or any(r.get('kind') == 'internal_transfer' for r in (cash, paid))):
                continue
            records = _split_members(n, proof, linked, fee_no)
            if not records:
                continue
        elif (recovered != -cash['amount_cents']
              or sum(line['fee_cents'] for line in lines) != -paid['amount_cents']):
            continue
        components = {f"historical-expense:{r['id']}:commission": amount(r['commission']) for r in records}
        allocations = [a for a in n.n['allocations'] if a['component_id'] in components
                       or a['payment_id'] == 'payment:'+paid['id']]
        if linked:
            if (len(linked) != len(records) or any(r.get('alipay_flow_no') != fee_no for r in records)
                    or len(allocations) != len(components)
                    or {a['component_id']:a['amount_cents'] for a in allocations} != components
                    or any(a['payment_id'] != 'payment:'+paid['id'] for a in allocations)):
                continue
        else:
            if (any(r.get('alipay_flow_no') for r in records) or allocations
                    or (paid['id'] in n.claimed_expense_flows and not pending) or 'payment:'+paid['id'] in n.payment_ids
                    or any(k not in n.components_by_id or n.components_by_id[k]['actuals']
                           or n.components_by_id[k]['estimate_cents'] != value for k,value in components.items())):
                continue
            for key, value in components.items():
                component = n.components_by_id[key]
                component['actuals'] = [dict(id=key+':paid', start=0, quantity=1, amount_cents=value,
                    final=True, evidence=dict(basis='verified_historical_fee_pair', cash_event_id=paid['id'],
                        source_id=component['source_basis']['source_id'], original_transaction_no=fee_no))]
                n.allocate_payment(paid, key, value, key)
            n.claimed_expense_flows.add(paid['id'])
            paid.update(kind='unclassified', source_category='historical_commission',
                        historical_expense_original_category=paid.get('source_category'))
        if pending:
            n.n['period_expense_candidates'].remove(pending[0])
            n.n['gaps'] = [r for r in n.n['gaps'] if r.get('id') != 'expense_allocation_required:'+paid['id']]
        if partial:
            cash['partial_principal'] = True
        paid['principal_payment_id'] = cash['id']
        cash.update(kind='unclassified', source_category='refill_compensation',
                    historical_expense_original_category=debit['reconciliation_type'],
                    principal_receipts=[dict(source_id='order_settlements:'+str(line['receipt_id']),
                        amount_cents=line['gross_cents']) for line in lines])
        n.claimed_expense_flows.add(cash['id'])


def _settled_base_fees(n, eligible):
    """Recover only an unambiguous service charge whose imported platform ID was blank."""
    from app.services.unified_finance_classification import exact_settlement_mirrors
    from app.services.unified_finance_pricing import iso_day
    from app.services.unified_finance_platform_extras import statement_key

    bills = defaultdict(list)
    fees = defaultdict(list)
    by_id = Counter()
    for row in n.tables.get('order_settlements', []):
        bills[row.get('order_no')].append(row)
        by_id[row.get('id')] += 1
    flows = n.tables.get('alipay_flows', [])
    # The credit and its service debit share the original Alipay transaction number.
    by_tx = defaultdict(list)
    # The importing order may also record the number of its own gross receipt.
    # Only the unique owner is compatible. A separate cost reference still vetoes the fee.
    orders_by_number = defaultdict(list)
    for owner in n.tables.get('orders', []):
        for number in re.split(r'[;；,，\s]+', str(owner.get('alipay_flow_no') or '')):
            if number:
                orders_by_number[number.split('_')[0]].append(owner)
    other_claims, occupied = set(), set()
    for table, rows in n.tables.items():
        if table in ('orders', 'alipay_flows'):
            continue
        for r in rows:
            for field in ('alipay_flow_no', 'pay_no'):
                if r.get(field):
                    other_claims.update(x.split('_')[0] for x in re.split(r'[;；,，\s]+', str(r[field])) if x)
            for field in ('alipay_flow_id', 'flow_id'):
                if r.get(field):
                    occupied.add(str(r[field]))
    pay_counts = Counter(r.get('pay_no') for r in n.tables.get('order_settlements', []))
    flow_counts = Counter(f.get('id') for f in flows)
    for f in flows:
        by_tx[str(f.get('transaction_no') or '').split('_')[0]].append(f)
        if f.get('account') != '企业号':
            continue
        code = str(f.get('related_order_no') or '')
        if f.get('transaction_type') != '交易付款':
            for oid in {f.get('platform_order_no'), code[5:] if code.startswith('T200P') else None}:
                if oid:
                    fees[oid].append(f)
    consumed, targets = {}, {}
    for record, order, _ in eligible.values():
        oid = record.get('order_no')
        if (not order or order.get('platform') != '淘宝' or order.get('status') != 'signed'
                or amount(order.get('refund_amount')) != 0 or order.get('refund_status')
                or not isinstance(oid, str) or not re.fullmatch(r'[0-9]{15,25}', oid)
                or iso_day(record.get('refill_date')) != iso_day(order.get('order_date'))
                or len(bills[oid]) != 2 or len(fees[oid]) != 1):
            continue
        flow = fees[oid][0]
        number = flow.get('transaction_no')
        owners = orders_by_number.get(number, [])
        if owners and (len(owners) != 1 or owners[0] is not order or order.get('alipay_flow_no') != number):
            continue
        if str(flow.get('id')) in occupied:
            continue
        text = str(flow.get('remark') or '')
        if (flow.get('platform_order_no') or flow.get('related_order_no') != 'T200P' + oid
                or flow.get('transaction_type') != '交易分账' or flow.get('reconciliation_type') != 'platform_fee'
                or not number or number in other_claims or len(by_tx[number]) != 2 or flow_counts[flow.get('id')] != 1
                or flow.get('balance') is None or not flow.get('transaction_time')
                or not iso_day(order.get('order_date'))
                or not text.endswith(f'基础软件服务费({oid})扣款')
                or text.count('基础软件服务费') != 1 or any(k in text for k in ('返还', '退款', '冲正', '撤销'))
                or set(re.findall(r'(?<![0-9])[0-9]{15,25}(?![0-9])', text)) != {oid}):
            continue
        lines = {r.get('entry_type'): r for r in bills[oid]}
        if set(lines) != {'交易付款', '交易分账'}:
            continue
        sale, charge = lines['交易付款'], lines['交易分账']
        credit, = (r for r in by_tx[number] if r is not flow)
        gross = amount(order.get('paid_amount'))
        if (str(credit.get('id')) in occupied or credit.get('transaction_no') != number or credit.get('transaction_type') != '交易付款'
                or credit.get('account') != '企业号' or credit.get('related_order_no') != 'T200P' + oid
                or credit.get('platform_order_no') not in (None, '', oid)
                or amount(credit.get('amount')) != gross or credit.get('balance') is None
                or flow_counts[credit.get('id')] != 1 or sale.get('pay_no') != statement_key(credit)
                or str(credit.get('transaction_time')) != str(sale.get('settle_time'))):
            continue
        if (not gross or amount(record.get('order_amount')) != gross or amount(sale.get('income')) != gross
                or amount(sale.get('expense')) != 0 or not amount(charge.get('expense'))
                or charge.get('remark') != text or any(r.get('source') != 'alipay' or not r.get('id')
                    or by_id[r['id']] != 1 or not r.get('pay_no') or pay_counts[r['pay_no']] != 1
                    or not iso_day(order.get('order_date')) <= (iso_day(r.get('settle_time')) or '') <= n.as_of
                    for r in bills[oid])):
            continue
        ref = 'order_settlements:' + str(charge['id'])
        consumed[ref] = oid
        targets['alipay:' + str(flow['id'])] = ref
    if not consumed:
        return {}
    return {key: link for key, link in exact_settlement_mirrors(n.tables, consumed).items()
            if targets.get(key) == link['source_id']}


def normalize(normalizer):
    n = normalizer
    records = n.tables.get('refill_records', [])
    counts = Counter(str(r.get('order_no') or '') for r in records)
    id_counts = Counter(r.get('id') for r in records)
    orders = defaultdict(list)
    for row in n.tables.get('orders', []):
        orders[str(row.get('order_no') or '')].append(row)
    eligible, groups = {}, defaultdict(list)
    for row in records:
        if row.get('alipay_flow_no'):
            groups[str(row['alipay_flow_no'])].append(row)
        oid = str(row.get('order_no') or '')
        month = n.month(row.get('refill_date'))
        matches = orders[oid]
        if not month:
            continue
        standalone = (not matches and bool(row.get('alipay_flow_no'))
                      and all(amount(row.get(k)) is not None for k in
                              ('commission', 'refill_freight', 'platform_fee', 'order_amount')))
        valid_order = (len(matches) == 1 and matches[0].get('is_refill')
                       and matches[0].get('status') in {'signed', 'completed', 'shipped'}
                       and amount(matches[0].get('refund_amount') or '0') == 0)
        closed_payment_candidate = (len(matches) == 1 and matches[0].get('is_refill')
            and matches[0].get('status') in {'cancelled', 'closed'} and bool(row.get('alipay_flow_no'))
            and amount(row.get('commission')) is not None)
        if (id_counts[row.get('id')] != 1 or counts[oid] != 1 or not (standalone or valid_order or closed_payment_candidate)):
            n.gap('historical_expense_identity_review',
                  '历史费用对应订单状态、退款或唯一身份待核；不套普通商品成本',
                  key=f'refill_records:{row.get("id")}', month=month)
            continue
        eligible[row['id']] = (row, matches[0] if valid_order or closed_payment_candidate else None, month)

    fee_events, fee_conflicts = defaultdict(list), set()
    mirrored = _settled_base_fees(n, eligible)
    for flow in n.tables.get('alipay_flows', []):
        oid = str(flow.get('platform_order_no') or '')
        event = n.cash_by_id.get(f'alipay:{flow.get("id")}')
        if not oid and event and event['id'] in mirrored:
            oid = mirrored[event['id']]['order_id']
        text = str(flow.get('remark') or '')
        if (not event or event['account_id'] != 'account:企业号'
                or flow.get('reconciliation_type') != 'platform_fee'
                or not any(word in text for word in ('基础软件服务费', '消费者体验提升计划服务费'))
                or not oid or not re.search(r'(?<![0-9])' + re.escape(oid) + r'(?![0-9])', text)):
            continue
        if (event['amount_cents'] >= 0 or event.get('transfer_id')
                or event['id'] in n.claimed_expense_flows):
            fee_conflicts.add(oid)
        else:
            fee_events[oid].append(event)

    # A payment can clear a group only if ALL original rows belong to it and
    # the explicit commission details add to the unique original debit.
    payments, conflicts = {}, set()
    for number, rows in groups.items():
        values = [amount(r.get('commission')) for r in rows]
        if not rows or any(r['id'] not in eligible for r in rows) or None in values:
            continue
        total = sum(values)
        events = [e for e in n.flows_by_no.get(number, [])
                  if e['amount_cents'] == -total and total > 0]
        if len(events) != 1:
            continue
        event = events[0]
        # A proven two-account movement or any specific competing cost is NOT
        # reclassified from a same-sized historical fee reference.
        claims = [a for a in n.n['allocations'] if a['payment_id'] == f'payment:{event["id"]}']
        safe_reserve = bool(claims) and all(n.components_by_id[a['component_id']]
            ['source_basis'].get('management_reserve') for a in claims)
        if (event.get('transfer_id') or event['id'] in n.budget_cash_ids
                or (event['id'] in n.claimed_expense_flows and not safe_reserve)
                or (claims and not safe_reserve)
                or event.get('source_category') not in {None, '', 'refill_transfer',
                    'refill_compensation', 'pending_review', 'other'}):
            conflicts.update(r['id'] for r in rows)
            continue
        payments[number] = event

    excluded = other_store_shares(n, eligible, groups, payments, fee_events, fee_conflicts)
    for identity, (row, order, month) in eligible.items():
        if identity in excluded:
            continue
        oid = str(row['order_no'])
        cancelled = bool(order and order.get('status') in {'cancelled', 'closed'})
        if cancelled and str(row.get('alipay_flow_no') or '') not in payments:
            n.gap('historical_expense_identity_review',
                '取消订单原费用缺精确付款证明；没有把未发生的商品费用重新算入',
                key=f'refill_records:{identity}', month=month)
            continue
        for field, category, label, owner in (
            ('commission', '历史佣金', '历史佣金', row),
            ('refill_freight', 'logistics', '历史快递费', row),
        ):
            if cancelled and field != 'commission':
                continue  # Only the independently proven fee survives cancellation.
            key = f'historical-expense:{identity}:{field}'
            value = amount(owner.get(field))
            default_freight = field == 'refill_freight' and owner.get(field) in (None, '')
            if default_freight:
                value = amount(n.settings.get('refill_freight_default') or '5')
            if field == 'commission' and identity in conflicts:
                n.gap('historical_expense_payment_conflict',
                      '历史佣金引用的付款已另有关联，保留原费用并核对，不能再扣一遍',
                      key=key, month=month, reserve=value)
                continue
            if value is None:
                n.gap('historical_expense_amount_missing',
                      label + '原明细缺金额；未用总额或本金补造',
                      key=key, month=month, blocking=True)
            # Use a period component: the original historical order remains
            # excluded from sales. Its identity stays visible in the evidence.
            component = n.component(None, month, category, value,
                reserve=value, key=key,
                source_basis={'source_id': f'refill_records:{identity}' if owner is row else f'orders:{order["id"]}',
                    'source_field': field, 'historical_order_id': oid,
                    'expense_label': label, 'rule': 'saved_historical_expense_detail_v1',
                    'saved_total_not_added': True, 'principal_not_revenue': True,
                    'sales_order_linked': order is not None,
                    'cancelled_order_verified_fee_only': cancelled,
                    'original_default_freight_used': default_freight})
            if default_freight:
                formula_id = key + ':formula'
                n.n['price_formula_rows'].append({'id': formula_id, 'order_id': oid,
                    'component_id': key, 'month': month, 'category': category,
                    'unit_amount_cents': value, 'quantity_numerator': 1, 'quantity_denominator': 1,
                    'amount_cents': value, 'source_version': 'existing_refill_import_freight_default_v1',
                    'formula_description': '缺原快递明细时保留原导入规则的每单快递预估；实账逐项覆盖',
                    'effective_on': row['refill_date']})
                component['source_basis']['estimate_formula_id'] = formula_id
            event = payments.get(str(row.get('alipay_flow_no') or '')) if field == 'commission' else None
            if event and value > 0:
                component['actuals'] = [{'id': key + ':paid', 'start': 0, 'quantity': 1,
                    'amount_cents': value, 'final': True,
                    'evidence': {'basis': 'exact_historical_commission_group_payment',
                        'source_id': f'refill_records:{identity}', 'cash_event_id': event['id'],
                        'original_transaction_no': row['alipay_flow_no']}}]
                event.setdefault('historical_expense_original_category', event.get('source_category'))
                event['kind'] = 'unclassified'
                event['source_category'] = 'historical_commission'
                n.allocate_payment(event, key, value, key)
                n.claimed_expense_flows.add(event['id'])

        if cancelled:
            continue

        gross = amount(order.get('paid_amount') if order else row.get('order_amount'))
        if gross is None:
            n.gap('historical_expense_amount_missing', '原订单金额缺失，平台税费不能补造',
                  key=f'refill_records:{identity}:rates', month=month, blocking=True)
            continue
        prefix = f'historical-expense:{identity}'
        basis = {'source_id': f'refill_records:{identity}', 'historical_order_id': oid,
                 'rule': 'saved_historical_expense_detail_v1',
                 'sales_order_linked': order is not None,
                 'saved_total_not_added': True, 'principal_not_revenue': True}
        if order is not None:
            n.platform_and_tax(order, oid, month, gross, period_key=prefix, extra_basis=basis)
        else:
            # The explicit expense record is a period-cost source, not a
            # fabricated sales order. Preserve its platform amount; never
            # apply Taobao's coupon rate to an unidentified other platform.
            n.component(None, month, 'platform', amount(row.get('platform_fee')), key=prefix+':platform',
                        source_basis={**basis, 'source_field': 'platform_fee'})
            n.platform_and_tax({'order_date': row['refill_date']}, oid, month, gross,
                period_key=prefix, extra_basis={**basis, 'tax_base_source_field': 'order_amount'}, categories=('tax',))
            n.n['manual_decisions'].append({'source_id': f'refill_records:{identity}',
                'decision': 'original_period_expense_record_without_sales_order',
                'sales_order_created': False, 'original_reference': oid})
        component = n.components_by_id[prefix + ':platform']
        component['source_basis']['expense_label'] = '历史平台费用'
        n.components_by_id[prefix + ':tax']['source_basis']['expense_label'] = '历史税费'
        saved = amount(row.get('platform_fee'))
        if saved is not None:
            component['conservative_cents'] = max(component['conservative_cents'] or 0, saved)
            component['source_basis']['saved_platform_candidate_cents'] = saved
        fees = fee_events[oid] if oid not in fee_conflicts else []
        if oid in fee_conflicts:
            n.gap('historical_platform_fee_coverage_review',
                '历史平台费有返还或其他费用引用，保留原费率预估，按原流水核对覆盖范围',
                key=prefix, month=month)
        observed_fee = sum(-e['amount_cents'] for e in fees)
        if fees:
            previous = sum(a['amount_cents'] for a in component['actuals'])
            if not component['actuals'] or previous < observed_fee:
                component['actuals'] = [{'id': prefix + ':platform:' + e['id'], 'start': 0, 'quantity': 1,
                    'amount_cents': -e['amount_cents'], 'final': False,
                    'evidence': {'basis': 'exact_historical_platform_fee_original',
                        'source_id': e['source_id'], 'cash_event_id': e['id'],
                        **({'settlement_source_id': mirrored[e['id']]['source_id']}
                           if e['id'] in mirrored else {})}} for e in fees]
            for e in fees:
                n.allocate_payment(e, component['id'], -e['amount_cents'], prefix + ':' + e['id'])
                n.claimed_expense_flows.add(e['id'])
    _reviewed_groups(n)
