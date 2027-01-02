import pytest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_purchase_evidence import purchase_mirrors
from app.services.unified_finance_inventory import normalize_inventory, EVIDENCE_SCHEMA, calculate_inventory


def source():
    def line(i, kind, amount, order=None):
        return dict(id=i, purchase_no='P'+str(i), alipay_flow_no='tx', supplier='板材供应商',
                    material_code='S', amount=amount, total_amount=amount, qty='1', unit_price=amount,
                    purchase_date='2026-06-25', payment_date='2026-06-25', payment_method='支付宝',
                    purchase_type=kind, payment_status='paid', related_order_no=order)
    rows = [line(1, '配件采购(已知供应商)', '2640'), line(2, '岩板纸单逐单已付', '220', 'O1'),
            line(3, '岩板纸单待分配', '2420')]
    rows[0]['remark'] = '支付宝流水备注（原文）：岩板原款'
    return {'as_of': '2026-07-01', 'tables': {'part_purchases': rows, 'alipay_flows': [
        dict(id=10, transaction_type='即时到账交易', transaction_no='tx', amount='-2640', account='主力号', remark='岩板原款',
             counterparty='板材供应商', transaction_time='2026-06-25T12:00:00+08:00')]}}


def test_original_purchase_is_preserved_but_detailed_split_counts_once():
    raw = source()
    snap = build_snapshot(source=raw)
    assert snap['tables'] == raw['tables']
    for key in ('purchase_headers', 'purchase_lines'):
        rows = snap['normalized'][key]
        assert len(rows) == 2 and sum(r['amount_cents'] for r in rows) == 264000
    assert snap['normalized']['manual_decisions'][0]['detail_ids'] == [2, 3]
    assert snap['normalized']['cash_events'][0]['amount_cents'] == -264000
    facts = normalize_inventory(snap)
    assert {r['id'] for r in facts['purchases']} == {'2','3'}
    assert sum(r['cost_versions'][0]['amount_cents'] for r in facts['purchases']) == 264000
    assert build_snapshot(source=snap) == snap
    snap['tables']['alipay_flows'][0]['amount'] = '-2641'
    assert normalize_inventory(snap)['input_hash'] != facts['input_hash']


@pytest.mark.parametrize('change', [
    lambda t: t['part_purchases'][2].update(amount='2419'),
    lambda t: t['part_purchases'][2].update(payment_date='2026-06-26'),
    lambda t: t['part_purchases'][1].update(supplier='不同'),
    lambda t: t['part_purchases'][0].update(related_order_no='O0'),
    lambda t: t['part_purchases'][0].update(source_file_id=8),
    lambda t: t['part_purchases'][0].update(tracking_no='existing'),
    lambda t: t['part_purchases'][0].update(remark='疑似岩板原款'),
    lambda t: t['part_purchases'][0].update(freight='10'),
    lambda t: t['part_purchases'][0].update(purchase_no='P2'),
    lambda t: t['part_purchases'][0].update(qty='0'),
    lambda t: t['part_purchases'][2].update(purchase_type='配件采购(已知供应商)'),
    lambda t: t['alipay_flows'].append(dict(t['alipay_flows'][0],id=11)),
    lambda t: t['alipay_flows'][0].update(amount='2640'),
    lambda t: t['alipay_flows'][0].update(related_order_no='other'),
    lambda t: t['part_purchases'][1].update(unit_price='230'),
    lambda t: t.update(part_returns=[dict(related_purchase_no='P1')]),
    lambda t: t.update(purchase_cost_sources=[dict(purchase_id=1)]),
    lambda t: t.update(inventory_lock_ledger=[dict(source_kind='purchase', source_id=1)]),
    lambda t: t.update(order_accessory_items=[dict(part_purchase_id=1)]),
])
def test_prevent_unjustified_dedup(change):
    raw = source()
    change(raw['tables'])
    assert not purchase_mirrors(raw['tables'], raw['as_of'])


def test_inventory_annotations_are_not_silently_discarded():
    raw = source()
    evidence = dict(schema=EVIDENCE_SCHEMA, cost_versions=[{'purchase_id': 1}])
    with pytest.raises(ValueError, match='summary_inventory_conflict'):
        normalize_inventory(raw, evidence=evidence)


def _prior(raw):
    from copy import deepcopy
    legacy = deepcopy(raw)
    legacy['tables']['alipay_flows'] = []
    return calculate_inventory(normalize_inventory(legacy))


def test_prior_full_unassigned_duplicate_has_audited_replacement_not_expense():
    raw = source()
    previous = _prior(raw)
    facts = normalize_inventory(raw)
    result = calculate_inventory(facts, previous=previous)
    assert not any(x['code'] == 'inventory_previous_cost_item_missing' for x in result['exceptions'])
    adjustment, = result['purchase_assignment_adjustments']
    assert adjustment['reason'] == 'summary_replaced_by_existing_details'
    assert adjustment['detail_ids'] == [2, 3] and adjustment['flow_id'] == 10
    assert adjustment['previous_cost_cents'] == 264000
    assert adjustment['cost_cents'] is None and adjustment['adjustment_cents'] is None
    assert not adjustment['is_additional_expense']
    assert sum(r['cost_cents'] for r in result['formula_rows']) == 264000
    assert not calculate_inventory(facts, previous=result)['purchase_assignment_adjustments']


@pytest.mark.parametrize('case', ['new_detail', 'changed_detail', 'changed_summary', 'no_current_detail',
                                  'allocated', 'changed_amount', 'missing_payment'])
def test_changed_or_partly_allocated_summary_still_requires_review(case):
    raw = source()
    if case == 'new_detail':
        raw['tables']['part_purchases'].pop()
    if case in ('changed_detail', 'changed_summary'):
        raw['tables']['part_purchases'][int(case=='changed_detail')]['remark'] = '旧版本'
    previous = _prior(raw)
    facts = normalize_inventory(source())
    if case == 'no_current_detail':
        facts['purchases'].pop()
    if case == 'allocated':
        facts['purchase_allocations'].append(dict(id='used', purchase_id='2', quantity_units=5000,
                                                   material_code='S', order_id='O1'))
    if case == 'changed_amount':
        facts['purchases'][0]['cost_versions'][0]['amount_cents'] += 1
    if case == 'missing_payment':
        facts.pop('purchase_summary_proofs', None)
    result = calculate_inventory(facts, previous=previous)
    assert any(x['code']=='inventory_previous_cost_item_missing' and
               x['source_id']=='purchase-allocation:unallocated:1' for x in result['exceptions'])
