"""Original, explicitly named platform services outside the base fee reserve."""
from collections import Counter, defaultdict
from hashlib import md5
import re


def normalize(n):
    orders = Counter(str(r.get('order_no') or '') for r in n.tables.get('orders', []))
    flows = n.tables.get('alipay_flows', [])
    identities = Counter(r.get('id') for r in flows)
    statements = {r.get('pay_no') for r in n.tables.get('order_settlements', [])}
    references = {str(r.get('alipay_flow_no')) for table in ('after_sales', 'daily_operations',
        'refill_records', 'outsourcing_expenses', 'brand_marketing') for r in n.tables.get(table, [])
        if r.get('alipay_flow_no')}
    rows = defaultdict(list)
    for flow in flows:
        text = str(flow.get('remark') or '')
        fee_pattern = r'消费者体验提升计划服务费_订单号(\d{12,30})'
        match = (re.fullmatch(fee_pattern, text.strip()) or
                 re.fullmatch(r'代扣款（扣款用途：' + fee_pattern + r'，付款方：[^\r\n]*）', text.strip()))
        if match:
            rows[match[1]].append(flow)
    for oid, source_rows in rows.items():
        order = n.active_orders.get(oid)
        # A saved confirmed whole platform cost may already include this fee;
        # its aggregate alone cannot establish the remaining coverage range.
        confirmed = bool(order and (order.get('platform_field_state') or {}).get('platform_fee_basis') == 'confirmed_amount')
        if not order or orders[oid] != 1 or confirmed:
            for row in source_rows:
                if f'alipay:{row.get("id")}' in n.cash_by_id:
                    n.gap('platform_extra_coverage_review',
                        '原件已写明额外平台服务费；订单不在本批有效销售或已有整项确认，先核原覆盖范围',
                        key=f'alipay:{row.get("id")}', month=n.month(order.get('order_date')) if order else None)
            continue
        # Positive returns need exact debit pairing, not arbitrary netting.
        events = [n.cash_by_id.get(f'alipay:{r.get("id")}') for r in source_rows]
        has_return = any(e and e['amount_cents'] >= 0 for e in events)
        for flow, event in zip(source_rows, events):
            if not event:
                continue
            key = f'platform-extra:{flow["id"]}'
            original_key = ':'.join(str(flow.get(k)) for k in
                ('account', 'transaction_no', 'transaction_type', 'amount', 'balance'))
            mirrored = 'ali:' + md5(original_key.encode('utf-8')).hexdigest()
            has_allocation = any(a['payment_id'] == f'payment:{event["id"]}' for a in n.n['allocations'])
            if (identities[flow['id']] != 1 or event['account_id'] not in {'account:企业号', 'account:个体户私账'}
                    or event['amount_cents'] >= 0 or flow.get('reconciliation_type') != 'platform_fee'
                    or str(flow.get('platform_order_no') or oid) != oid
                    or mirrored in statements or str(flow.get('transaction_no')) in references
                    or event['id'] in n.claimed_expense_flows or has_allocation
                    or event.get('kind') == 'internal_transfer'):
                n.gap('platform_extra_coverage_review',
                    '额外平台服务费存在退款、镜像或其他费用引用；未重复列支',
                    key=event['id'], month=n.month(order['order_date']))
                continue
            value = -event['amount_cents']
            n.component(oid, n.month(order['order_date']), 'platform', value, actual=None if has_return else value,
                evidence={'source_id': event['source_id'], 'cash_event_id': event['id'],
                    'basis': 'exact_named_consumer_experience_service'}, key=key,
                source_basis={'source_id': event['source_id'], 'expense_label': '消费者体验提升计划服务费',
                    'rule': 'explicit_platform_extra_original_v1',
                    'order_identity_basis': 'original_remark_exact_order_number',
                    'management_reserve': has_return, 'payment_cash_id': event['id'],
                    'base_fee_reserve_unchanged': True})
            if has_return:
                n.gap('platform_extra_refund_pairing_review',
                    '额外平台服务费有返还待配对，先保留原扣款成本，未把未配对返还当利润',
                    key=event['id'], month=n.month(order['order_date']),
                    component=key, reserve=value, blocking=True)
            n.allocate_payment(event, key, value, key)
            n.claimed_expense_flows.add(event['id'])
