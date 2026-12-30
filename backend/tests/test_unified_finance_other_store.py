import pytest

from app.services import unified_finance_parameters as mp
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_historical_expenses import source, historical


def sample(mixed=True):
    raw = source()
    t = raw['tables']
    r = dict(t['refill_records'][0], id=2, order_no='2234567890123456', remark='淘宝孚格家居', order_amount='35')
    t['refill_records'] = [*t['refill_records'], r] if mixed else [r]
    t['alipay_flows'][0]['amount'] = '-30' if mixed else '-15'
    return raw


def with_scope(monkeypatch, scope='淘宝孚格家居'):
    import app.services.unified_finance_historical_expenses as module
    original = module.normalize

    def scoped(n):
        prior = n.master
        n.master = {'external_store_names': [scope]}
        try:
            original(n)
        finally:
            n.master = prior
    monkeypatch.setattr(module, 'normalize', scoped)


@pytest.mark.parametrize('mixed', [True, False])
@pytest.mark.parametrize('suffix', ['', ' (原支付时间5-17, 随经手人5.20批转账, 2026-07-11裁定改期)'])
def test_store_scope_preserves_full_debit_and_offsets_only_own_share(monkeypatch, mixed, suffix):
    raw = sample(mixed)
    raw['tables']['refill_records'][-1]['remark'] += suffix
    old = build_snapshot(source=raw)
    assert len(historical(old)) == (8 if mixed else 4)
    with_scope(monkeypatch)
    snap = build_snapshot(source=raw)
    assert snap['tables'] == old['tables']
    assert historical(snap) == [r for r in historical(old) if r['id'].startswith('historical-expense:1:')]
    result = calculate(snap)['datasets']
    cash, = result['cash_treatment']
    assert cash['noncost_cents'] == 1500 and cash['pending_cents'] == cash['excess_cents'] == 0
    assert cash['allocated_cents'] == (1500 if mixed else 0)
    assert cash['amount_cents'] == (-3000 if mixed else -1500)
    assert cash['needs_review'] and '回款另核' in cash['treatment']
    if mixed:
        payment, = result['payments']
        assert payment['paid_cents'] == 3000 and payment['other_store_cents'] == 1500
        assert payment['available_cents'] == payment['allocated_cents'] == 1500
        assert payment['unallocated_cents'] == payment['refunded_cents'] == 0
    else:
        assert not result['payments']


@pytest.mark.parametrize('case', ['missing', 'mismatch', 'store_in_own_order', 'substring', 'different', 'duplicate', 'other_category'])
def test_do_not_remove_on_weak_or_conflicting_evidence(monkeypatch, case):
    raw = sample()
    tables = raw['tables']
    row = tables['refill_records'][-1]
    if case == 'missing':
        tables['alipay_flows'] = []
    elif case == 'mismatch':
        tables['alipay_flows'][0]['amount'] = '-29.99'
    elif case == 'store_in_own_order':
        tables['orders'].append(dict(tables['orders'][0], id=2, order_no=row['order_no']))
    elif case == 'substring':
        row['remark'] += ' 待确认'
    elif case == 'duplicate':
        tables['alipay_flows'].append(dict(tables['alipay_flows'][0], id=2))
    elif case == 'other_category':
        tables['alipay_flows'][0]['reconciliation_type'] = 'other'
    before = build_snapshot(source=raw)
    with_scope(monkeypatch, '另外一家店' if case == 'different' else '淘宝孚格家居')
    snap = build_snapshot(source=raw)
    assert historical(snap) == historical(before)
    if case not in ('substring', 'different'):
        assert any(g['code'] == 'historical_store_scope_conflict' for g in snap['normalized']['gaps'])


@pytest.mark.parametrize('value', ['淘宝', '畔色木作的店', '淘宝.*', '甲乙丙丁戊|甲乙丙丁戊'])
def test_unsafe_store_scope_rejected(value):
    with pytest.raises(ValueError):
        mp.check({**mp.OTHER_STORE_ROW, '设置': value, mp.RESULT: len(value)})


def test_store_name_verified_through_master_formula():
    row = mp.OTHER_STORE_ROW
    assert mp.check({**row, mp.RESULT: len(row['设置'])}) == len(row['设置'])
    with pytest.raises(ValueError):
        mp.check({**row, mp.RESULT: 0})


def test_store_parameter_migration_rejects_drift_and_requires_formula_readback():
    rows = [{'规则': '房租年额（元）', '类型': mp.MONEY, '设置': '40000', mp.RESULT: 4000000, '处理说明': '年额'}]
    spec = {'shape': mp.shape(rows)}
    first = mp.plan_store_scope(rows, spec)
    assert first['verified_spec'] is None and first['append'] == mp.OTHER_STORE_ROW
    row = first['append']
    with pytest.raises(ValueError):
        mp.plan_store_scope([*rows, row], spec)
    row[mp.RESULT] = len(row['设置'])
    next_step = mp.plan_store_scope([*rows, row], spec)
    assert next_step['append'] is None and next_step['verified_spec']['shape'] == mp.shape([*rows, row])
    assert spec['shape'] == mp.shape(rows) and mp.RESULT not in mp.OTHER_STORE_ROW
    for changed in [[*rows, row, row], [{**rows[0], '处理说明':'改动'}, row],
                    [*rows, {**row, '设置':'其他店测试户', mp.RESULT:6}]]:
        with pytest.raises(ValueError):
            mp.plan_store_scope(changed, spec)
