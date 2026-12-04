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


def apply_purchase_evidence(snapshot):
    """Mutate only the caller's copied normalized facts; return a visible audit."""
    n = snapshot.get('normalized'); tables = snapshot.get('tables', {})
    if not isinstance(n, dict):
        return []
    evidence = snapshot.get('purchase_cost_evidence') or []
    links = {r['key']: r for r in tables.get('purchase_cost_links', []) if r.get('active') is True}
    if not links and not evidence:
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
