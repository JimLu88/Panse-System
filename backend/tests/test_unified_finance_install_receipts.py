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
