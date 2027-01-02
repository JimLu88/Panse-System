import pytest

from app.services.unified_finance_hash import canonical_digest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_settlement_evidence import order, flow, source, component


def fixture():
    tx, sha = "1"*28, "b"*64
    row = dict(flow_id=1, transaction_no=tx, merchant_no="M1", service_id=3,
               order_id=1, order_no="O1", document_sha256=sha, source_line=8,
               settlement_sha256="a"*64, state="交易成功", direction="支出", amount_cents=7600)
    ev = dict(schema="panse.phone-repayment-evidence.v1", documents={sha: dict(verified_original=True)},
              installation_receipts=[row], installation_digest=canonical_digest([row]))
    cash = flow(amount="-76", transaction_no=tx, reconciliation_type="install",
                reconciliation_status="matched", related_order_no="M1", platform_order_no="O1")
    w = dict(id=3, matched_order_no="O1", status="交易成功", service_type="家具|安装",
             match_method="manual", net_amount="76", finished_time="2026-07-03")
    return source(orders=[order(actual_install="76")], alipay_flows=[cash], wanshifu_orders=[w]), ev


def test_one_final_install_payment_not_an_additional_cost():
    raw, ev = fixture()
    old = calculate(build_snapshot(source=raw))
    snap = build_snapshot(source=raw, cash_direction_evidence=ev)
    new = calculate(snap)
    assert component(new, "install")["paid_cents"] == 7600
    assert component(old, "install")["cost_cents"] == component(new, "install")["cost_cents"] == 7600
    assert new["datasets"]["cash_events"] == old["datasets"]["cash_events"]
    assert not new["datasets"]["cash_treatment"][0]["needs_review"]
    assert not any(g["code"] == "expense_allocation_required" for g in snap["normalized"]["gaps"])


@pytest.mark.parametrize("case", ["merchant", "order", "refund", "different", "duplicate", "old_auto",
                                 "unverified", "overlap", "amount", "cancelled", "unmatched", "wrong_doc"])
def test_unconfirmed_or_already_claimed_install_preserves_open_cash(case):
    raw, ev = fixture()
    t = raw["tables"]
    cash, = t["alipay_flows"]
    bill, = t["wanshifu_orders"]
    if case == "merchant":
        cash["related_order_no"] = "changed"
    elif case == "order":
        cash["platform_order_no"] = "another"
    elif case == "refund":
        t["alipay_flows"].append(dict(cash, id=2, amount="76", reconciliation_type="refund_in",
                                      transaction_no=cash["transaction_no"]+"_1"))
    elif case == "different":
        bill["net_amount"] = "75"
    elif case == "duplicate":
        t["wanshifu_orders"].append(dict(bill, id=4))
    elif case == "old_auto":
        bill["match_method"] = "name_city"
    elif case == "unverified":
        ev["documents"] = {}
    elif case == "overlap":
        t["after_sales_payment_links"] = [dict(id=2, alipay_flow_id=1)]
    elif case == "amount":
        cash["amount"] = "-77"
    elif case == "cancelled":
        bill["status"] = "交易关闭"
    elif case == "unmatched":
        cash["reconciliation_status"] = "open"
    elif case == "wrong_doc":
        ev["installation_receipts"][0]["state"] = "交易关闭"
        ev["installation_digest"] = canonical_digest(ev["installation_receipts"])
    snap = build_snapshot(source=raw, cash_direction_evidence=ev)
    assert not snap["normalized"]["allocations"]
    assert any(g["code"] == "expense_allocation_required" for g in snap["normalized"]["gaps"])


@pytest.mark.parametrize("duplicate", [True, False])
def test_never_reuse_original_or_accept_edited_manifest(duplicate):
    raw, ev = fixture()
    if duplicate:
        ev["installation_receipts"] *= 2
        ev["installation_digest"] = canonical_digest(ev["installation_receipts"])
    else:
        ev["installation_receipts"][0]["service_id"] = 4
    with pytest.raises(ValueError, match="installation_receipt"):
        build_snapshot(source=raw, cash_direction_evidence=ev)


def discounted(discount=1):
    raw, ev = fixture()
    t = raw['tables']
    paid = 7600 - discount
    t['alipay_flows'][0]['amount'] = f'-{paid//100}.{paid%100:02d}'
    t['wanshifu_orders'][0].update(wsf_order_no='S3', service_fee='76')
    ev['documents']['c'*64] = dict(kind='wanshifu_annual', verified_original=True)
    proof, = ev['installation_receipts']
    proof.update(amount_cents=paid, service_original=dict(document_sha256='c'*64, line=34,
                 service_no='S3', gross_cents=7600, random_discount_cents=discount,
                 cash_cents=paid, primary_only=True))
    ev['installation_digest'] = canonical_digest([proof])
    return raw, ev


@pytest.mark.parametrize('discount', [0, 1, 12])
def test_original_operands_reach_feishu_and_clear_exact_cash(discount):
    from tests.test_unified_finance_formula_extensions import calculation
    raw, ev = discounted(discount)
    result = calculate(build_snapshot(source=raw, cash_direction_evidence=ev))
    row = component(result, 'install')
    assert row['cost_cents'] == row['actual_cents'] == row['paid_cents'] == 7600-discount
    assert not result['datasets']['cash_treatment'][0]['needs_review']
    assert raw['tables']['orders'][0]['actual_install'] == '76'
    assert raw['tables']['wanshifu_orders'][0]['net_amount'] == '76'
    calc = calculation()
    inputs = calc.write_inputs(result, write=False)['foundation_13']['records']
    lines = [r for r in inputs if '万师傅第34行' in r.get('内容/订单','')]
    assert sorted(r['实际分'] for r in lines) == ([-discount,7600] if discount else [7600])
    assert len({r['覆盖编号'] for r in lines}) == 1
    span, = [v for v in result['formula_rows'] if v.get('installation_original')]
    span['installation_original']['random_discount_cents'] += 1
    with pytest.raises(ValueError, match='installation_original_scope'):
        calc.write_inputs(result, write=False)


@pytest.mark.parametrize('key,value', [('gross_cents', 7599), ('random_discount_cents', 0),
    ('random_discount_cents', True), ('random_discount_cents', -1), ('cash_cents', 7600),
    ('service_no','S1'), ('primary_only', False), ('document_sha256','b'*64), ('line',0),
    ('drop',None), ('refund','0.01'), ('unverified',False), ('duplicate',None), ('repair',None)])
def test_install_never_infers_discount_or_claims_unclear_receipt(key,value):
    raw, ev = discounted()
    proof, = ev['installation_receipts']
    t = raw['tables']
    if key == 'drop':
        del proof['service_original']
    elif key == 'refund':
        t['orders'][0]['refund_amount'] = value
    elif key == 'unverified':
        ev['documents']['c'*64]['verified_original'] = value
    elif key == 'duplicate':
        t['wanshifu_orders'].append(dict(t['wanshifu_orders'][0], id=9, matched_order_no=None))
    elif key == 'repair':
        t['wanshifu_orders'][0]['service_type'] = '家具|维修'
    else:
        proof['service_original'][key] = value
    ev['installation_digest'] = canonical_digest([proof])
    snap = build_snapshot(source=raw, cash_direction_evidence=ev)
    assert not snap['normalized']['allocations']
    assert any(g['code'] == 'expense_allocation_required' for g in snap['normalized']['gaps'])


@pytest.mark.parametrize("conflict", [
    None, "unrelated", "same_amount", "cancel", "refund", "wrong_parent", "different_product",
    "factory_source", "factory_amount", "two_items", "two_services", "two_payments",
    "extra_order", "different_settlement", "existing_payment", "after_sales", "before_shipping",
    "no_discount_proof", "wrong_order_id", "unpaid", "wrong_merchant", "different_ship_day",
])
def test_installation_on_confirmed_topup_only_clears_original_reserved_main(conflict):
    from copy import deepcopy
    from tests.test_unified_finance_formula_extensions import calculation
    raw, ev = discounted()
    t = raw['tables']
    base, child = "123456789012345678", "223456789012345678"
    common = dict(ship_date="2026-06-26", product_name="实木茶几")
    parent = order(**common, order_no=base, actual_install="76", install_fee="76", est_install="70",
                   actual_cost="200", actual_logistics="90", actual_packing="40",
                   remark=child+"补差价单费用归入：打包40、物流90、安装76元")
    addon = order(**common, id=2, order_no=child, actual_install="0", install_fee="0",
                  remark="用户确认补差价无独立成本，成本归主订单 "+base)
    t['orders'] = [parent, addon]
    a = dict(id=11, source_order_id=1, platform_order_no=base, factory_bill_amount="200",
             settlement_payment_id=4, payment_status="paid", factory_cost_type="normal")
    b = dict(a, id=12, source_order_id=2, platform_order_no=child, related_primary_order_no=base,
             factory_cost_type="same_order_topup", factory_bill_amount="0")
    t['factory_orders'] = [a, b]
    rec = dict(id=9, order_no=base, extra_order_no1=child, qty=1, settle_price="200", source_file_hash="d"*64)
    t['factory_recon_items'] = [rec]
    cash, = t['alipay_flows']
    cash["platform_order_no"] = base
    bill, = t['wanshifu_orders']
    bill.update(matched_order_no=child, created_time="2026-06-30")
    proof, = ev['installation_receipts']
    proof.update(order_no=base, service_order_no=child, service_order_id=2,
                 factory_item_id=9, factory_sha256="d"*64)
    if conflict == "unrelated":
        parent['remark'] = ''
    elif conflict == "same_amount":
        addon['remark'] = ''
    elif conflict == "cancel":
        addon['status'] = 'cancelled'
    elif conflict == "refund":
        addon['refund_amount'] = '1'
    elif conflict == "wrong_parent":
        b['related_primary_order_no'] = 'other'
    elif conflict == "different_product":
        addon['product_name'] = '衣架'
    elif conflict == "factory_source":
        rec['source_file_hash'] = 'a'*64
    elif conflict == "factory_amount":
        rec['settle_price'] = '199'
    elif conflict == "two_items":
        t['factory_recon_items'].append(dict(rec, id=10))
    elif conflict == "two_services":
        t['wanshifu_orders'].append(dict(bill, id=4, matched_order_no=base, wsf_order_no="S4"))
    elif conflict == "two_payments":
        t['alipay_flows'].append(dict(cash, id=2, transaction_no="2"*28, platform_order_no=child))
    elif conflict == "extra_order":
        rec['extra_order_no2'] = "third"
    elif conflict == "different_settlement":
        b["settlement_payment_id"] = 3
    elif conflict == "existing_payment":
        t['supplier_bill_payments'] = [dict(id=5, flow_id=1, bill_id=9, amount='75.99')]
    elif conflict == "after_sales":
        t['after_sales'] = [dict(id=8, platform_order_no=child)]
    elif conflict == "before_shipping":
        bill['created_time'] = '2026-06-10'
    elif conflict == "no_discount_proof":
        del proof['service_original']
    elif conflict == "wrong_order_id":
        proof['service_order_id'] = 99
    elif conflict == "unpaid":
        b['payment_status'] = 'open'
    elif conflict == "wrong_merchant":
        proof['merchant_no'] = 'other'
    elif conflict == "different_ship_day":
        addon['ship_date'] = '2026-06-24'
    ev['installation_digest'] = canonical_digest([proof])
    original = deepcopy(raw)
    previous = build_snapshot(source=raw)
    current = build_snapshot(source=raw, cash_direction_evidence=ev)
    old = calculate(previous)
    result = calculate(current)
    assert original == raw
    assert old['datasets']['cash_events'] == result['datasets']['cash_events']
    if conflict:
        assert previous['normalized']['allocations'] == current['normalized']['allocations']
        for key in ('cash_treatment', 'payments', 'components'):
            assert old['datasets'][key] == result['datasets'][key]
        return
    install, = [r for r in result['datasets']['components'] if r['category'] == 'install']
    assert install['order_id'] == base
    assert install['month'] == '2026-06'
    assert install['cost_cents'] == install['actual_cents'] == install['paid_cents'] == 7599
    assert not result['datasets']['cash_treatment'][0]['needs_review']
    lines = calculation().write_inputs(result, write=False)['foundation_13']['records']
    operands = [r for r in lines if '万师傅第34行' in r.get('内容/订单','')]
    assert sorted(r['实际分'] for r in operands) == [-1,7600]
    assert len({r['覆盖编号'] for r in operands}) == 1


@pytest.mark.parametrize('case', [
    'distinct', 'same_no', 'no_no', 'same_gross', 'same_net', 'unknown', 'install',
    'hybrid', 'no_annual', 'refund', 'earlier', 'no_date', 'extra', 'conflicting_fee',
    'not_finished', 'shared_payment', 'duplicate_no', 'same_id', 'transferred',
])
def test_first_install_and_independent_repair(case):
    from copy import deepcopy
    raw, ev = discounted()
    t = raw['tables']
    order_row, = t['orders']
    order_row.update(ship_date='2026-06-29')
    bill, = t['wanshifu_orders']
    bill.update(created_time='2026-07-01', finished_time='2026-07-03T12:00:00+08:00')
    repair = dict(bill, id=4, wsf_order_no='R4', service_type='家具|维修',
                  net_amount='98', service_fee='98', match_method='name_city',
                  created_time='2026-07-03T15:00:00+08:00', finished_time='2026-07-04')
    t['wanshifu_orders'].append(repair)
    proof, = ev['installation_receipts']
    if case == 'same_no':
        repair['wsf_order_no'] = 'S3'
    elif case == 'same_id':
        repair['id'] = 3
    elif case == 'no_no':
        repair['wsf_order_no'] = None
    elif case in ('same_gross', 'same_net'):
        repair['net_amount'] = repair['service_fee'] = '76' if case == 'same_gross' else '75.99'
    elif case in ('unknown', 'install', 'hybrid'):
        repair['service_type'] = {'unknown': '', 'install': '家具|安装', 'hybrid': '安装维修'}[case]
    elif case == 'no_annual':
        proof.pop('service_original')
        proof['amount_cents'] = 7600
        t['alipay_flows'][0]['amount'] = '-76'
    elif case == 'refund':
        order_row['refund_amount'] = '1'
    elif case == 'earlier':
        repair['created_time'] = '2026-07-03T11:59:59+08:00'
    elif case == 'no_date':
        repair['created_time'] = None
    elif case == 'extra':
        t['wanshifu_orders'].append(dict(bill, id=5, wsf_order_no='S5'))
    elif case == 'conflicting_fee':
        repair['service_fee'] = '99'
    elif case == 'not_finished':
        repair['status'] = '交易关闭'
    elif case == 'shared_payment':
        t['after_sales_payment_links'] = [dict(id=1, wanshifu_order_id=4, alipay_flow_id=1)]
    elif case == 'duplicate_no':
        t['wanshifu_orders'].append(dict(repair, id=5, matched_order_no=None))
    elif case == 'transferred':
        proof['service_order_no'] = 'O2'
    ev['installation_digest'] = canonical_digest([proof])
    before = deepcopy(raw)
    snap = build_snapshot(source=raw, cash_direction_evidence=ev)
    assert raw == before
    if case == 'distinct':
        row = component(calculate(snap), 'install')
        assert row['paid_cents'] == row['cost_cents'] == 7599
        assert len(snap['normalized']['allocations']) == 1
    else:
        assert not snap['normalized']['allocations']
