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
    for flow in n.tables.get('alipay_flows', []):
        oid = str(flow.get('platform_order_no') or '')
        event = n.cash_by_id.get(f'alipay:{flow.get("id")}')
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
                        'source_id': e['source_id'], 'cash_event_id': e['id']}} for e in fees]
            for e in fees:
                n.allocate_payment(e, component['id'], -e['amount_cents'], prefix + ':' + e['id'])
                n.claimed_expense_flows.add(e['id'])
