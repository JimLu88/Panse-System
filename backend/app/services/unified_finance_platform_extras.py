"""Original, explicitly named platform services outside the base fee reserve."""
from collections import Counter, defaultdict
from hashlib import md5
import re


SERVICE_LABEL = '消费者体验提升计划服务费'


def service_order(remark):
    text = str(remark or '').strip()
    pattern = SERVICE_LABEL + r'_订单号(\d{12,30})'
    match = (re.fullmatch(pattern, text) or
             re.fullmatch(r'代扣款（扣款用途：' + pattern + r'，付款方：[^\r\n]*）', text))
    return match[1] if match else None


def statement_key(flow):
    key = ':'.join(str(flow.get(k)) for k in
                   ('account','transaction_no','transaction_type','amount','balance'))
    return 'ali:' + md5(key.encode('utf-8')).hexdigest()


def debit_identity(flow):
    return (flow.get('account'), flow.get('transaction_no'))


def normalize(n):
    orders = Counter(str(r.get('order_no') or '') for r in n.tables.get('orders', []))
    flows = n.tables.get('alipay_flows', [])
    identities = Counter(r.get('id') for r in flows)
    statements = {r.get('pay_no') for r in n.tables.get('order_settlements', [])}
    references = {str(r.get('alipay_flow_no')) for table in ('after_sales', 'daily_operations',
        'refill_records', 'outsourcing_expenses', 'brand_marketing') for r in n.tables.get(table, [])
        if r.get('alipay_flow_no')}
    promotions = {str(r['alipay_flow_no']) for r in n.tables.get('promotion_flows', [])
                  if r.get('alipay_flow_no')}
    rows = defaultdict(list)
    debits = Counter(debit_identity(f) for f in flows
                     if service_order(f.get('remark')) and str(f.get('amount')).startswith('-'))
    def usable(flow, event, oid, *, service=True):
        if not event:
            return False
        mirrored = statement_key(flow)
        if service and (not flow.get('transaction_no') or str(flow['transaction_no']) in promotions
                        or debits[debit_identity(flow)] != 1):
            return False
        return (identities[flow['id']] == 1 and event['account_id'] in {'account:企业号', 'account:个体户私账'}
            and event['amount_cents'] < 0 and flow.get('reconciliation_type') == 'platform_fee'
            and str(flow.get('platform_order_no') or oid) == oid and mirrored not in statements
            and str(flow.get('transaction_no')) not in references
            and event['id'] not in n.claimed_expense_flows and event.get('kind') != 'internal_transfer'
            and not any(a['payment_id'] == f'payment:{event["id"]}' for a in n.n['allocations']))
    for flow in flows:
        oid = service_order(flow.get('remark'))
        if oid:
            rows[oid].append(flow)
    for oid, source_rows in rows.items():
        order = n.orders.get(oid)
        sales_linked = oid in n.active_orders
        # A saved confirmed whole platform cost may already include this fee;
        # its aggregate alone cannot establish the remaining coverage range.
        confirmed = bool(order and (order.get('platform_field_state') or {}).get('platform_fee_basis') == 'confirmed_amount')
        provisional_month = order is None
        events = [n.cash_by_id.get(f'alipay:{r.get("id")}') for r in source_rows]
        base = n.components_by_id.get(f'order:{oid}:platform')
        receipts = [r for r in n.n['receivables'] if r['order_id'] == oid]
        base_fee = receipts[0].get('settlement_fee_cents') if len(receipts) == 1 else None
        complete_extra = all(usable(f, e, oid) for f, e in zip(source_rows, events))
        saved = n.amount(order, 'platform_fee', oid) if confirmed else None
        if confirmed and orders[oid] == 1 and base and type(base_fee) is int and complete_extra:
            known = sum(a['amount_cents'] for a in base['actuals'])
            extra = sum(-e['amount_cents'] for e in events)
            # Exact closure of the confirmed WHOLE fee with its own order's
            # original base settlement and named extra debits: clear, not add.
            if saved is not None and saved > 0 and saved == known == base_fee + extra:
                for event in events:
                    n.allocate_payment(event, base['id'], -event['amount_cents'], 'confirmed-extra:'+event['id'])
                    n.claimed_expense_flows.add(event['id'])
                base['source_basis']['confirmed_extra_source_ids'] = [e['source_id'] for e in events]
                continue
            # A historical zero was already disproved by explicit base-fee
            # statements. It cannot certify that this different debit is paid.
            if (saved == 0 and base_fee > 0 and known == base_fee and base['actuals']
                    and all(not a['final'] and (a.get('evidence') or {}).get('basis') ==
                        'explicit_software_service_fee; activity_estimate_not_released' for a in base['actuals'])):
                confirmed = False
        if orders[oid] > 1 or confirmed or (order and not n.month(order.get('order_date'))):
            for row in source_rows:
                if f'alipay:{row.get("id")}' in n.cash_by_id:
                    n.gap('platform_extra_coverage_review',
                        '原件已写明额外平台服务费；原订单身份、日期或整项确认覆盖范围待核',
                        key=f'alipay:{row.get("id")}', month=n.month(order.get('order_date')) if order else None)
            continue
        # Positive returns need exact debit pairing, not arbitrary netting.
        has_return = any(e and e['amount_cents'] >= 0 for e in events)
        for flow, event in zip(source_rows, events):
            if not event:
                continue
            expense_month = n.month(order['order_date']) if order else event['date'][:7]
            key = f'platform-extra:{flow["id"]}'
            if not usable(flow, event, oid):
                n.gap('platform_extra_coverage_review',
                    '额外平台服务费存在退款、镜像或其他费用引用；未重复列支',
                    key=event['id'], month=expense_month)
                continue
            value = -event['amount_cents']
            n.component(oid if sales_linked else None, expense_month, 'platform', value,
                actual=None if has_return or provisional_month else value,
                evidence={'source_id': event['source_id'], 'cash_event_id': event['id'],
                    'basis': 'exact_named_consumer_experience_service'}, key=key,
                source_basis={'source_id': event['source_id'], 'expense_label': '消费者体验提升计划服务费',
                    'rule': 'explicit_platform_extra_original_v1',
                    'original_order_id': oid, 'sales_order_included': sales_linked,
                    'expense_month_provisional': provisional_month,
                    'order_identity_basis': 'original_remark_exact_order_number',
                    'management_reserve': has_return or provisional_month, 'payment_cash_id': event['id'],
                    'base_fee_reserve_unchanged': True})
            if has_return:
                n.gap('platform_extra_refund_pairing_review',
                    '额外平台服务费有返还待配对，先保留原扣款成本，未把未配对返还当利润',
                    key=event['id'], month=expense_month,
                    component=key, reserve=value, blocking=True)
            if provisional_month:
                n.gap('platform_extra_order_month_missing',
                    '已按原扣款金额保留费用，暂列付款月；原订单缺失，取得订单后改归原月份，不再新增扣费',
                    key=event['id'], month=expense_month, component=key, reserve=value, blocking=True)
            n.allocate_payment(event, key, value, key)
            n.claimed_expense_flows.add(event['id'])

    parents = defaultdict(set)
    for child in n.tables.get("order_details",[]):
        if child.get("source")=="import" and child.get("sub_order_no") and not child.get("bom_material_code"):
            parents[str(child["sub_order_no"])].add(str(child.get("order_no")))
    recoup = defaultdict(list)
    for flow in flows:
        match=re.fullmatch(r"代扣款（扣款用途：(\d{12,30})售后退款追缴消费券返还金额）",str(flow.get("remark") or "").strip())
        if match:
            recoup[match[1]].append(flow)
    for sub, items in recoup.items():
        if len(items)!=1 or len(parents[sub])!=1 or sub in n.orders:
            continue
        oid=next(iter(parents[sub]))
        base=n.components_by_id.get(f"order:{oid}:platform")
        flow=items[0]
        event=n.cash_by_id.get(f"alipay:{flow.get('id')}")
        if (not base or orders[oid]!=1 or oid not in n.active_orders or not usable(flow,event,sub,service=False)
                or str(flow.get("platform_order_no"))!=sub or not flow.get("transaction_no")
                or sum(f.get("transaction_no")==flow["transaction_no"] for f in flows)!=1
                or base.get("conservative_cents")!=0 or base.get("estimate_cents")!=0
                or not base["actuals"] or any(a.get("evidence",{}).get("basis")!=
                "explicit_software_service_fee; activity_estimate_not_released" for a in base["actuals"])):
            continue
        def cents(row,key):
            return n.amount(row,key,f"statement:{row['id']}")
        records=[r for r in n.tables.get("order_settlements",[]) if str(r.get("order_no"))==oid]
        coupon=[r for r in records if "消费券代付资金扣回(" in str(r.get("remark"))]
        credits=[r for r in coupon if f"消费券代付资金扣回({sub})退款" in r["remark"]]
        value=-event["amount_cents"]
        if (len(credits)!=1 or (cents(credits[0],"income") or 0)<value
            or any("追缴" in str(r.get("remark")) or r.get("pay_no")==flow["transaction_no"] for r in records)
            or any(cents(r,k) is None for r in coupon for k in ("income","expense"))
            or sum(cents(r,"income")-cents(r,"expense") for r in coupon)!=0):
            continue
        key=f"coupon-recapture:{flow['id']}"
        n.component(oid,base["month"],"platform",value,actual=value,
            evidence={"source_id":event["source_id"],"cash_event_id":event["id"],"basis":"exact_coupon_recapture"},
            source_basis={"sub_order":sub,"offset_statements":[r["id"] for r in coupon]},key=key)
        n.allocate_payment(event,key,value,key)
        n.claimed_expense_flows.add(event["id"])
