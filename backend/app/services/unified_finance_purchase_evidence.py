"""Replay frozen purchase allocations against exact, still-unsettled cost scopes.

No live reads or legacy writes. Cost coverage uses integer cents of the original
estimate, so replacing glass never replaces the remaining hardware estimate.
The original product-price formula and its full estimate remain unchanged.
"""
from collections import defaultdict
from copy import deepcopy
from fractions import Fraction
from math import lcm

from app.services.unified_finance_pricing import money_cents, iso_day


def _amount(value):
    if isinstance(value, bool) or value is None:
        raise ValueError('采购金额缺失或无效')
    amount = money_cents(value)
    if amount is None or amount < 0:
        raise ValueError('采购金额缺失或无效')
    return amount


def allocation_operands(amount, quantities):
    """Independent integer proof, also the original inputs for Feishu formulas."""
    if type(amount) is not int or amount < 0 or not quantities:
        raise ValueError('采购分摊输入无效')
    weights = {key: Fraction(str(value)) for key, value in quantities.items()}
    if any(value <= 0 for value in weights.values()):
        raise ValueError('采购分配数量无效')
    scale = lcm(*(value.denominator for value in weights.values()))
    weights = {key: int(value * scale) for key, value in weights.items()}
    denominator = sum(weights.values())
    if max([denominator, amount] + [amount * w for w in weights.values()]) > 999_999_999_999_999:
        raise ValueError('采购分摊超出表格精确整数范围')
    parts = {key: divmod(amount * value, denominator) for key, value in weights.items()}
    tail = amount - sum(value[0] for value in parts.values())
    ranking = sorted(parts, key=lambda key: (-parts[key][1], key))
    return {key: {'amount_cents': amount, 'weight': weights[key], 'denominator': denominator,
        'sequence': sorted(parts).index(key), 'floor_cents': parts[key][0],
        'remainder': parts[key][1], 'extra_cent': int(ranking.index(key) < tail),
        'allocated_cents': parts[key][0] + int(ranking.index(key) < tail)} for key in parts}


def purchase_mirrors(tables, cutoff):
    """Identify an imported Alipay summary duplicated by a complete paper split.

    A matching amount alone is insufficient. Returned or independently used
    lines cannot be projected as a summary. Never modify the captured records.
    """
    groups, flows = defaultdict(list), defaultdict(list)
    for row in tables.get('part_purchases', []):
        if row.get('alipay_flow_no'):
            groups[row['alipay_flow_no']].append(row)
    if not any(len(v) > 2 for v in groups.values()):
        return {}
    for flow in tables.get('alipay_flows', []):
        if flow.get('transaction_no') in groups:
            flows[flow['transaction_no']].append(flow)
    linked = {str(r.get('purchase_id')) for t in ('purchase_cost_links', 'purchase_cost_sources')
              for r in tables.get(t, [])}
    linked.update(str(r.get('part_purchase_id')) for r in tables.get('order_accessory_items', []))
    linked.update(str(r.get('source_id')) for r in tables.get('inventory_lock_ledger', [])
                  if r.get('source_kind') in ('purchase', 'part_purchase'))
    returned = {r.get('related_purchase_no') for r in tables.get('part_returns', [])}
    result = {}
    for number, rows in groups.items():
        if len(rows) < 3 or len(flows[number]) != 1:
            continue
        flow = flows[number][0]
        try:
            head, = [r for r in rows if r.get('purchase_type') == '配件采购(已知供应商)']
            detail = [r for r in rows if r is not head]
            tail, = [r for r in detail if r.get('purchase_type') == '岩板纸单待分配']
            ordered = [r for r in detail if r is not tail]
            text = flow.get('remark')
            if (flow.get('related_order_no') or flow.get('platform_order_no')
                    or flow.get('reconciliation_type') not in (None, '', 'parts', 'boguan_payment')
                    or flow.get('transaction_type') != '即时到账交易'):
                continue
            paid = iso_day(flow['transaction_time'])
            total = -money_cents(flow['amount'])
            if (not number.strip() or not flow.get('id') or flow.get('account') != '主力号'
                    or not text or '岩板' not in text or head.get('remark') != '支付宝流水备注（原文）：' + text
                    or head.get('related_order_no') or tail.get('related_order_no')
                    or not head.get('material_code') or not head.get('supplier')
                    or iso_day(head.get('purchase_date')) != paid or not paid or paid > cutoff
                    or total <= 0 or _amount(head['amount']) != total
                    or sum(_amount(r['amount']) for r in detail) != total
                    or len({r.get('id') for r in rows}) != len(rows)
                    or len({r.get('purchase_no') for r in rows}) != len(rows)
                    or len({r.get('related_order_no') for r in ordered}) != len(ordered)
                    or any(not r.get('related_order_no') or r.get('purchase_type') != '岩板纸单逐单已付'
                           for r in ordered)
                    or any(not r.get('id') or not r.get('purchase_no') or str(r['id']) in linked
                           or r['purchase_no'] in returned or r.get('source_file_id') or r.get('tracking_no')
                           or r.get('payment_method') != '支付宝' or r.get('payment_status') != 'paid'
                           or r.get('material_code') != head['material_code']
                           or r.get('supplier') != flow.get('counterparty')
                           or iso_day(r.get('payment_date')) != paid
                           or not iso_day(r.get('purchase_date')) <= paid
                           or not r.get('qty') or Fraction(str(r['qty'])) <= 0
                           or Fraction(str(r['qty'])) * _amount(r['unit_price']) != _amount(r['amount'])
                           or _amount(r['amount']) <= 0 or _amount(r['total_amount']) != _amount(r['amount'])
                           or _amount(r.get('freight') or '0') != 0 for r in rows)):
                continue
            from app.services.unified_finance_hash import canonical_digest
            result[str(head['id'])] = dict(summary_id=head['id'], flow_id=flow['id'],
                payment_proof=canonical_digest({k: flow.get(k) for k in ('id', 'account', 'transaction_no',
                    'amount', 'transaction_time', 'counterparty', 'remark', 'transaction_type')}),
                detail_ids=sorted(r['id'] for r in detail), amount_cents=total)
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
            continue
    return result


def _rock_slips(snapshot, rows, eligible, cash, components):
    """Use only paid, order-specific lines of a balanced slip. Never consume its remainder."""
    from datetime import date
    from decimal import Decimal
    from app.services.verified_parts_cost import recorded_rock_allowance
    t, n = snapshot['tables'], snapshot['normalized']
    mirrors = purchase_mirrors(t, snapshot.get('as_of'))
    lines = [r for r in t['part_purchases'] if str(r.get('id')) not in mirrors]
    slips = [p for p in lines if p.get('purchase_type') == '岩板纸单逐单已付']
    for p in slips:
        oid, number = p.get('related_order_no'), p.get('alipay_flow_no')
        cid = f'order:{oid}:parts'
        comp = components.get(cid)
        if not oid or not isinstance(number, str) or not comp or not p.get('purchase_no') or not p.get('material_code'):
            continue
        # A recorded link, including a deliberately released one, supersedes this old path.
        siblings = [r for r in lines if r.get('alipay_flow_no') == number]
        pids = {r['id'] for r in siblings}
        if (not p.get('supplier') or not number.strip()
                or sum(r.get('related_order_no') == oid for r in slips) != 1
                or any(r.get('purchase_id') in pids for r in t.get('purchase_cost_links', []))
                or any(r.get('related_purchase_no') in {x.get('purchase_no') for x in siblings}
                       for r in t.get('part_returns', []))):
            continue
        try:
            order, = [r for r in t['orders'] if r.get('order_no') == oid]
            flow, = [r for r in t['alipay_flows'] if r.get('transaction_no') == number]
            sku = order.get('sku_code')
            product, = [r for r in t.get('pricing_sku', []) if r.get('sku_code') == sku]
            prices, = [r for r in t.get('pricing_sku_costs', []) if r.get('sku_code') == sku]
            eid = 'alipay:' + str(flow['id'])
            event = cash[eid]
            candidate, = [r for r in n.get('period_expense_candidates', []) if r.get('cash_event_id') == eid]
            amount, base = _amount(p['amount']), _amount(order['est_parts'])
            qty = Decimal(str(p['qty']))
            value = recorded_rock_allowance(str(order.get('remark') or ''), date.fromisoformat(iso_day(order['ship_date'])),
                                           qty, Decimal(base) / 100)
            if (not sku or not isinstance(order.get('remark'), str) or order.get('status') != 'signed' or _amount(order['refund_amount'])
                    or not 0 < qty == Decimal(str(order['qty'])) or not 0 < amount == _amount(value)
                    or iso_day(order['ship_date']) > snapshot['as_of']
                    or _amount(product.get('external_parts_cost')) <= 0 or _amount(prices.get('rock_slab')) <= 0
                    or not iso_day(p['purchase_date']) <= iso_day(p['payment_date']) == event['date'] <= snapshot['as_of']
                    or len(siblings) != len(pids) or len({r['purchase_no'] for r in siblings}) != len(pids)
                    or any(r.get('payment_status') != 'paid' or r.get('supplier') != p.get('supplier')
                           or r.get('payment_date') != p.get('payment_date') or not r.get('purchase_no')
                           or _amount(r['amount']) <= 0 for r in siblings)
                    or sum(_amount(r['amount']) for r in siblings) != -event['amount_cents']
                    or candidate.get('amount_cents') != -event['amount_cents'] or candidate.get('category') != '配件'
                    or candidate.get('deduplication_confirmed') or event.get('kind') == 'internal_transfer'
                    or any(eid in b.get('fund_cash_event_ids', []) for b in n.get('budgets', []))
                    or any(r.get('cash_event_id') == eid for r in n.get('payments', []))
                    or comp.get('actuals') or comp.get('quantity') != 1 or comp.get('estimate_cents') != base
                    or comp.get('conservative_cents') not in (None, base) or eligible.get(cid)
                    or any(r.get('order_id') == order['id'] for r in t.get('purchase_cost_links', []))):
                continue
            key = f"rock-slip:{p['id']}:{oid}"
            allocation = allocation_operands(amount, {key: qty})[key]
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        row = dict(allocation, id='purchase-allocation:' + key, link_key=key, purchase_id=p['id'],
                   purchase_no=p['purchase_no'], order_id=oid, month=comp['month'], category='parts',
                   quantity=str(qty), purchase_quantity=str(qty), subcomponent='rock_slab',
                   component_id=cid, original_estimate_cents=base, replaced_estimate_cents=amount,
                   source_basis=dict(component='rock_slab', purchase_id=p['id'], flow_id=flow['id'],
                                     basis='recorded_order_component_decision', sku_code=sku),
                   cash_event_id=eid, status='pending_review', reason=None)
        # A paid paper line proves cash, not which material it replaced.
        # Preserve the historical path for snapshots without an accessory list.
        related = [a for a in t.get('order_accessory_items', [])
                   if a.get('order_id') == order['id'] or a.get('order_no') == oid]
        if related:
            matching = [a for a in related if a.get('material_code') == p['material_code']]
            if (len(matching) != 1 or matching[0].get('order_id') not in (None, order['id'])
                    or matching[0].get('order_no') not in (None, '', oid)
                    or matching[0].get('part_purchase_id') not in (None, p['id'])
                    or matching[0].get('is_factory_provided')):
                row['reason'] = '岩板采购编码与订单配件未唯一对应，核对原单和物料，保留预估'
            else:
                try:
                    if Decimal(str(matching[0].get('qty_required'))) != qty:
                        row['reason'] = '岩板采购数量与订单配件不一致，保留预估'
                except (ValueError, ArithmeticError):
                    row['reason'] = '岩板订单配件数量缺失，保留预估'
            row['source_basis']['material_code'] = p['material_code']
            if row['reason']:
                # The paid line amount remains visible, but the replacement is unknown.
                row.pop('replaced_estimate_cents')
        rows.append(row)
        if not row['reason']:
            eligible[cid].append(row)


def apply_purchase_evidence(snapshot):
    """Mutate only the caller's copied normalized facts; return a visible audit."""
    n = snapshot.get('normalized'); tables = snapshot.get('tables', {})
    if not isinstance(n, dict):
        return []
    evidence = snapshot.get('purchase_cost_evidence') or []
    links = {r['key']: r for r in tables.get('purchase_cost_links', []) if r.get('active') is True}
    has_slips = any(p.get('purchase_type') == '岩板纸单逐单已付' for p in tables.get('part_purchases', []))
    if not links and not evidence and not has_slips:
        return []
    purchases = {r['id']: r for r in tables.get('part_purchases', [])}
    orders = {r['id']: r for r in tables.get('orders', [])}
    source_flows = {r['id']: r for r in tables.get('alipay_flows', [])}
    cash = {r['id']: r for r in n.get('cash_events', [])}
    components = {r['id']: r for r in n.get('components', [])}
    indexed = defaultdict(list)
    for order in evidence:
        for entry in order.get('entries', []):
            indexed[entry.get('link_key')].append((order, entry))
    by_purchase = defaultdict(list)
    for key, link in links.items():
        by_purchase[link['purchase_id']].append(key)
    operands, failures = {}, {}
    for pid, keys in by_purchase.items():
        try:
            purchase = purchases[pid]
            if sum(Fraction(str(links[k]['qty'])) for k in keys) != Fraction(str(purchase['qty'])):
                raise ValueError('采购数量没有完整分配')
            operands.update(allocation_operands(_amount(purchase.get('amount')), {k: links[k]['qty'] for k in keys}))
        except (ValueError, KeyError, TypeError, ZeroDivisionError) as exc:
            failures.update({key: str(exc) for key in keys})
    rows, eligible = [], defaultdict(list)
    for key, link in sorted(links.items()):
        row = {'id': 'purchase-allocation:' + key, 'link_key': key, 'purchase_id': link['purchase_id'],
               'status': 'pending_review', 'reason': None, **operands.get(key, {})}
        rows.append(row)
        try:
            if key in failures:
                raise ValueError(failures[key])
            if len(indexed[key]) != 1:
                raise ValueError('缺少唯一的冻结采购分摊凭据')
            proof, entry = indexed[key][0]
            order = orders[link['order_id']]; purchase = purchases[link['purchase_id']]
            oid = str(order['order_no'])
            row.update(order_id=oid, month=iso_day(order.get('order_date'))[:7] if iso_day(order.get('order_date')) else '',
                       purchase_no=purchase.get('purchase_no'), quantity=str(link['qty']),
                       purchase_quantity=str(purchase['qty']), source_file_id=purchase.get('source_file_id'))
            if _amount(order.get('refund_amount') or '0') > 0:
                raise ValueError('订单已有退款，采购范围须重新核对')
            affected_returns = [r for r in tables.get('part_returns', [])
                if purchase.get('purchase_no') and r.get('related_purchase_no') == purchase['purchase_no']
                and (not purchase.get('material_code') or not r.get('material_code')
                     or r['material_code'] == purchase['material_code'])
                and (not iso_day(r.get('processed_at')) or iso_day(r['processed_at']) <= snapshot['as_of'])]
            if affected_returns:
                row['return_ids'] = [r.get('id') for r in affected_returns]
                raise ValueError('原采购存在退货、报废或维修记录，须核对实际保留范围')
            if (proof.get('order_id') != order['id'] or proof.get('order_no') != oid
                    or proof.get('sku_code') != order.get('sku_code')
                    or Fraction(str(proof.get('order_qty'))) != Fraction(str(order.get('qty')))
                    or entry.get('purchase_id') != purchase['id'] or entry.get('kind') != link.get('kind')
                    or entry.get('basis') != link.get('basis') or entry.get('status') != 'verified'
                    or key not in proof.get('applied_link_keys', [])):
                raise ValueError(entry.get('reason') or '采购关联尚未通过同单同项核验')
            if (entry.get('allocation_method') != 'quantity_largest_remainder_cent_v1'
                    or Fraction(str(entry.get('qty'))) != Fraction(str(link['qty']))
                    or _amount(entry.get('allocated_amount')) != row['allocated_cents']):
                raise ValueError('冻结分摊与原采购数量金额不一致')
            event = cash.get('alipay:' + str(entry.get('flow_id')))
            if not event or event['amount_cents'] >= 0 or event.get('kind') == 'internal_transfer':
                raise ValueError('缺少本期有效的实际付款流水')
            flow = source_flows.get(entry.get('flow_id'), {})
            number = purchase.get('alipay_flow_no')
            siblings = [p for p in purchases.values() if p.get('alipay_flow_no') == number]
            if (not number or flow.get('transaction_no') != number or purchase.get('payment_status') != 'paid'
                    or sum(_amount(p.get('amount')) for p in siblings) != -event['amount_cents']
                    or any(p.get('payment_status') != 'paid' for p in siblings)):
                raise ValueError('原采购付款范围与冻结凭据不一致')
            if (entry.get('source_file_id') != purchase.get('source_file_id')
                    or _amount(entry.get('purchase_line_amount')) != row['amount_cents']
                    or Fraction(str(entry.get('purchase_quantity'))) != Fraction(str(purchase['qty']))):
                raise ValueError('原票金额数量或来源已改变')
            if any(event['id'] in b.get('fund_cash_event_ids', []) for b in n.get('budgets', [])):
                raise ValueError('同笔付款已用于预算，不能重复核销采购')
            day = iso_day(purchase.get('purchase_date'))
            if day and day > snapshot['as_of']:
                raise ValueError('采购晚于本批截止日')
            category = 'wood' if entry.get('kind') == 'finished_goods' else 'parts'
            cid = f'order:{oid}:{category}'
            component = components.get(cid)
            basis = entry.get('basis') or {}
            replacement = _amount(entry.get('replaced_estimate'))
            base = _amount(basis.get('estimate') if category == 'wood' else basis.get('est_parts'))
            if not component and category == 'wood' and proof.get('purchased_finished_goods') is True:
                # A confirmed whole purchased product need not invent zero BOM
                # subparts. Only an exact full factory/physical estimate qualifies.
                whole = components.get(f'order:{oid}:unallocated_product_cost')
                if (whole and whole.get('estimate_cents') == base == replacement
                        and _amount(basis.get('theoretical_cost')) == base):
                    cid = whole['id']; component = whole
                    category = '外购成品'
            if (not component or component.get('actuals') or component.get('quantity') != 1
                    or component.get('estimate_cents') != base
                    or component.get('conservative_cents') not in (None, base)
                    or replacement > base or not entry.get('component')):
                raise ValueError('当前费用范围与采购原估算不一致，保留原成本')
            row.update(category=category, component_id=cid, subcomponent=entry['component'],
                       replaced_estimate_cents=replacement, cash_event_id=event['id'],
                       source_basis=deepcopy(entry), original_estimate_cents=base)
            eligible[cid].append(row)
        except (ValueError, KeyError, TypeError, ZeroDivisionError) as exc:
            row['reason'] = str(exc)
    if has_slips:
        _rock_slips(snapshot, rows, eligible, cash, components)
    # Validate complete groups before changing a single cost or cash allocation.
    for cid, group in eligible.items():
        component = components[cid]
        if (len({r['subcomponent'] for r in group}) != len(group)
                or sum(r['replaced_estimate_cents'] for r in group) > component['estimate_cents']):
            for row in group:
                row['reason'] = '同一配件预估被重复覆盖或超过原估算'
    payments = {r['id']: r for r in n.get('payments', [])}
    existing_cash = defaultdict(int)
    for allocation in n.get('allocations', []):
        payment = payments.get(allocation['payment_id'], {})
        existing_cash[payment.get('cash_event_id')] += allocation['amount_cents']
    flows = defaultdict(list)
    for row in rows:
        if row.get('cash_event_id') and not row['reason']:
            flows[row['cash_event_id']].append(row)
    for event_id, group in flows.items():
        reserved_elsewhere = any(c.get('source_basis', {}).get('payment_cash_id') == event_id
                                for c in n.get('components', []))
        if existing_cash[event_id] or reserved_elsewhere or sum(r['allocated_cents'] for r in group) > -cash[event_id]['amount_cents']:
            for row in group:
                row['reason'] = '同笔付款已有其他费用占用或分摊超过实际支出'
    for cid, group in eligible.items():
        accepted = [r for r in group if not r['reason']]
        if not accepted:
            continue
        component = components[cid]; cursor = 0
        component['quantity'] = max(1, component['estimate_cents'])
        component['source_basis']['coverage_unit'] = '原预估金额分；不是产品件数'
        for row in accepted:
            replacement = row['replaced_estimate_cents']; target = component
            if replacement == 0:
                target = {**deepcopy(component), 'id': cid + ':zero-basis:' + row['link_key'],
                          'quantity': 1, 'estimate_cents': 0, 'conservative_cents': 0, 'actuals': [],
                          'source_basis': {'original_component_id': cid, 'zero_estimate_purchase': True}}
                n['components'].append(target)
            target['actuals'].append({'id': 'purchase-cost:' + row['link_key'], 'start': cursor if replacement else 0,
                'quantity': replacement or 1, 'amount_cents': row['allocated_cents'], 'final': True,
                'evidence': {'source': 'verified_purchase_cost_link', 'link_key': row['link_key'],
                             'original': row['source_basis'], 'formula_id': row['id']}})
            cursor += replacement
            row.update(status='applied', applied_component_id=target['id'])
            if row['category'] == '外购成品':
                target['category'] = '外购成品'
                n['gaps'] = [g for g in n.get('gaps', []) if not
                    (g.get('code') == 'legacy_cost_unsplit' and g.get('component_id') == cid)]
            pid = 'payment:' + row['cash_event_id']
            if row['allocated_cents']:
                if pid not in payments:
                    payment = {'id': pid, 'cash_event_id': row['cash_event_id'], 'refund_cash_event_ids': []}
                    n.setdefault('payments', []).append(payment); payments[pid] = payment
                n.setdefault('allocations', []).append({'id': 'allocation:purchase:' + row['link_key'],
                    'payment_id': pid, 'component_id': target['id'], 'amount_cents': row['allocated_cents']})
    # Clearing candidates remain visible only for the unallocated remainder.
    cleared = defaultdict(int)
    for row in rows:
        if row['status'] == 'applied':
            cleared[row['cash_event_id']] += row['allocated_cents']
        else:
            n.setdefault('gaps', []).append({'id': 'purchase-evidence:' + row['link_key'],
                'code': 'purchase_evidence_pending', 'source_id': row['link_key'],
                'message': row['reason'] or '采购分摊待核', 'blocking': True,
                'action': '核对采购原件、精确订单和付款，保留对应原预估'})
    for candidate in n.get('period_expense_candidates', []):
        eid = candidate.get('cash_event_id')
        if eid in cleared and candidate.get('amount_cents') is not None:
            candidate['amount_cents'] = max(0, candidate['amount_cents'] - cleared[eid])
            candidate['deduplication_confirmed'] = candidate['amount_cents'] == 0
    complete_cash = {eid for eid, amount in cleared.items() if amount == -cash[eid]['amount_cents']}
    n['gaps'] = [g for g in n.get('gaps', []) if g.get('id') not in
                 {'expense_allocation_required:' + eid for eid in complete_cash}]
    return rows
