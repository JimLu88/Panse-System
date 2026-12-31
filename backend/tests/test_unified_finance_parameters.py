"""Independent guards for Feishu parameters, attribution and generation selection."""
from types import SimpleNamespace
import pytest

from app.services import unified_finance_parameters as mp
from app.services import unified_finance_notes as notes
from app.services import unified_finance_cost_tables as ct
from app.services import unified_finance_settlement_evidence as se
from tests.test_unified_finance_notes import prepare, save, snapshot


def setting(name, raw, actual):
    return {"规则":name, "设置":raw, "类型":mp.unit_for(name), "生效值":actual, "处理说明":"test"}


@pytest.mark.parametrize("label,text,result", [
    ("金额（元）", "0.001", 0),
    ("费率（%）", "0.00001", 0),
    ("税率（%）", "1e1", 100000),
    ("房租生效日", "20260229", 20260229),
    ("截止日整数", "20261301", 20261301),
    ("含税（元）", "12.00 ", 1200),
    ("比例", "0", False),
    ("上限", "9007199254740993", 9007199254740993),
    ("木样识别", "木样||样块", 6),
    ("取消状态", "closed|closed", 13),
    ("报销（元）","-12",-1200),
    ("税率（%）", "100.0001", 1000001),
    ("暂估","10",None),
])
def test_master_rejects_unrepresentable_and_ambiguous_cells(label,text,result):
    with pytest.raises(ValueError):
        mp.check(setting(label,text,result))


def test_date_leap_and_zero_switch():
    assert mp.check(setting("房租生效日","20280229",20280229)) == 20280229
    assert mp.check(setting(mp.INCOME[0],"暂停",0)) == 0


def test_type_swap_with_matching_numeric_value():
    with pytest.raises(ValueError):
        mp.check(dict(setting('费用（元）','0',0), 类型=mp.INT))


def test_shape_not_row_position():
    a=setting('税率（%）','1',10000)
    b=setting('房租生效日','20260101',20260101)
    assert mp.shape([a,b])==mp.shape([b,a])
    assert mp.shape([a,b])!=mp.shape([a,a])
    assert mp.shape([a,b])!=mp.shape([a,dict(b,处理说明='changed')])


def test_formula_binding_must_not_guess_latest_by_suffix():
    calc=SimpleNamespace(actual_formula_name=lambda k,c:c+'__g2')
    fields={name:{"type":20} for name in ("最终扣费","最终扣费__g2","最终扣费__g9","原预估")}
    for k in ct.TABLES:
        assert ct.current_columns(calc,k,fields)=={"最终扣费__g2"}
    fields["最终扣费__g2"]["type"]=1
    with pytest.raises(ValueError):
        ct.current_columns(calc,"coverage_parts",fields)


def test_missing_active_formula_never_reveals_obsolete_one():
    with pytest.raises(ValueError):
        ct.current_columns(SimpleNamespace(actual_formula_name=lambda k,c:c+'__g3'),"coverage_parts",{"最终扣费":{"type":20}})


@pytest.mark.parametrize("word",["已 退广告费","广告费？","营销推广￥３","软件订阅三百元","广告费５０％","疑\u200b似广告费","营销推广 1/3",
    "广告费30.50", "软件订阅 ３０", "广告费2026-14", "123456789物流费 50", "广告费 3,000", "运费 123456789 123456788"])
def test_obfuscated_notes(word):
    raw=snapshot()
    cash=raw['normalized']['cash_events'][0]
    note=SimpleNamespace(id=4,row_id='reserve:1',table_key='input_components',note=word,origin='erp',revision=1)
    info={'cash_id':cash['id'],'cash_anchor':notes._anchor(cash),'component_id':'reserve:1'}
    assert notes._apply_one(raw,note,info)['state']=='needs_detail'
    assert raw==snapshot()


def both(db, a, b):
    raw,batch=prepare(db)
    save(db,batch,a)
    notes.save_note(db,batch_id=batch.id,table_key='input_cash_events',row_id='alipay:1',
                    note=b,expected_revision=0,author='test',origin='feishu')
    return raw,notes.apply_notes(db,raw,persist=False)['normalized']


def test_allocation_conflict_before_first_mutation(finance_db_session):
    raw,n=both(finance_db_session,"123456789 物流费","推广费")
    assert n['allocations']==raw['normalized']['allocations']
    assert n['components']==raw['normalized']['components']
    assert [x['state']for x in n['note_resolutions']]==['needs_detail']*2


def test_identical_double_allocation_once(finance_db_session):
    _,n=both(finance_db_session,"123456789 物流费","123456789 物流费")
    assert [x['state']for x in n['note_resolutions']]==['applied_to_preview','already_matched']
    assert sum(x['amount_cents'] for x in n['allocations'])==1000


def test_cross_entry_withdrawal_is_not_conflict(finance_db_session):
    _,n=both(finance_db_session,"广告费","")
    assert n['components'][0]['category']=='营销推广'


def reviews(orders, lines):
    return list(se.service_review(dict(orders=orders,packing_bills=lines),'2026-12-10',
                 {"取消状态":["closed"],"木样识别":["样块"]}))


def test_future_archives_and_exclusions():
    assert reviews([], [dict(id=1,row_date="2026-12-11"),dict(id=2,excluded=True)])==[]


def test_duplicate_parent_rejects_raw_candidate():
    rows=[dict(order_no='A')]*2
    held=reviews(rows,[dict(id=1,order_no='A',packing_fee='123')])
    assert len(held)==1 and not held[0]['candidate']


def test_same_date_allowed_and_zero_does_not_verify():
    row=dict(id=3,matched_order_no='B',row_date='2026-02-01',packing_fee='0')
    assert reviews([dict(order_no='B',order_date='2026-02-01')],[row])==[]
    assert not se.service_bills(dict(packing_bills=[row]),'2026-12-10')


def test_missing_dates_and_cost_not_treated_as_zero():
    hold=reviews([dict(order_no='A')],[dict(id=3,matched_order_no='A')])[0]
    assert hold['amount'] is None and '日期不完整' in hold['reasons']


def test_intersection_counted_once():
    hold=reviews([dict(order_no='A',status='closed',product_name='样块',order_date='2026-08-09')],
            [dict(id=4,matched_order_no='A',row_date='2026-08-08',packing_fee='1.80')])
    assert len(hold)==1 and len(hold[0]['reasons'])==3 and hold[0]['amount']==180

def test_real_readback_substitution_and_tamper_detection(finance_db_session):
    from app.services import unified_finance_store as store
    db=finance_db_session
    _,batch=prepare(db)
    amounts={"orders":{"123456789":{"gross_cents":10000}}}
    signature=mp.persist_amounts(db,batch,amounts)
    batch.verification={**batch.verification,"feishu_amounts_hash":signature}
    db.flush()
    assert mp.returned_rows(db,batch,"orders")==amounts["orders"]
    assert mp.persist_amounts(db,batch,amounts)==signature
    with pytest.raises(ValueError):
        mp.persist_amounts(db,batch,{"orders":{}})
    receipt=store.control(db,f"feishu_amounts:{batch.id}")
    receipt.payload={**receipt.payload,"batch_id":batch.id+1}
    db.flush()
    with pytest.raises(ValueError):
        mp.returned_rows(db,batch,"orders")


def test_legacy_no_receipt():
    assert mp.returned_rows(None, SimpleNamespace(verification={}), "months") is None


def sample_result():
    r={"datasets":{"orders":[{"id":"a"}],"months":[{"id":"2026-01"}]}}
    v={key:{"current:"+row:{label:None for label in cols}} for key,row,cols in [
        ("calculation_02","a",mp.SUMMARY),("calculation_03","2026-01",mp.MONTH),
        ("calculation_04","2026-01",mp.MONTH)]}
    return r,v


def test_null_not_zero_and_old_batch_not_adopted():
    r,v=sample_result()
    assert mp.readback_amounts(v,r,"current")["months"]["2026-01"]["profit_cents"] is None
    v["calculation_03"]["current:2026-01"]["利润分"]=0
    with pytest.raises(ValueError):
        mp.readback_amounts(v,r,"current")
    with pytest.raises(KeyError):
        mp.readback_amounts(v,r,"previous")


def test_changed_or_extra_order_raises():
    r,v=sample_result()
    v["calculation_02"]["current:a"]["成本分"]=0
    with pytest.raises(ValueError):
        mp.readback_amounts(v,r,"current")
    v["calculation_02"]["current:b"]={}
    with pytest.raises(ValueError):
        mp.readback_amounts(v,r,"current")


def prior_case():
    from tests.test_unified_finance_source import flow
    oid = "1234567890123456789"
    row = dict(setting(mp.PRIOR_SALES, "启用", 1), 处理说明=mp.PRIOR_SALES_HELP)
    cash = flow(account="企业号", transaction_no="202511050001", transaction_type="交易分账",
                amount="85", platform_order_no=oid, related_order_no="T200P"+oid,
                reconciliation_type="customer_payment")
    source = dict(order_no=oid, order_day="2025-11-05", sheet="订单", row=3)
    fact = dict(flow_id=1, order_no=oid, order_day=source["order_day"], cash_day="2026-05-01",
                transaction_digest=mp.cost.digest(cash["transaction_no"]), amount_cents=8500,
                transaction_type=cash["transaction_type"], refs=[dict(source, sha256=x*64) for x in "ab"])
    return row, cash, fact


def verified_scope(row, facts):
    return mp.prior_sales_scope({mp.PRIOR_SALES: row}, {
        "prior_sales": {"facts": facts, "digest": mp.cost.digest(facts)}})


def normalize_prior(master, cash, start=2026):
    from app.services.unified_finance_source import _Normalizer
    from tests.test_unified_finance_source import make_source
    n = _Normalizer(make_source(alipay_flows=[cash]), "2027-01-01", 2027,
                    financial_history_start_year=start)
    n.master = master
    n.normalize_cash()
    return n.n


def test_matched_old_split_does_not_create_new_sales_or_remove_cash():
    row, cash, fact = prior_case()
    prior = normalize_prior(verified_scope(row, [fact]), cash)
    ordinary = normalize_prior(None, cash)
    assert prior["cash_events"] == ordinary["cash_events"]
    assert prior["cash_events"][0]["amount_cents"] == 8500
    assert prior["orders"] == ordinary["orders"] == []
    assert [g["code"] for g in prior["gaps"]] == ["historical_split_settlement_review"]
    assert prior["gaps"][0]["blocking"]
    assert ordinary["gaps"][0]["code"] == "unmatched_cash_order"
    assert prior["manual_decisions"][0]["order_day"] == "2025-11-05"


@pytest.mark.parametrize("change", [
    dict(amount="85.01"), dict(transaction_type="转账"), dict(account="主力号"),
    dict(related_order_no=None), dict(platform_order_no="1234567890123456799"),
    dict(id=2), dict(transaction_no="202511050002"), dict(transaction_time="2026-05-02"),
    dict(amount="-85", reconciliation_type="refund"),
])
def test_prior_cash_cannot_reuse_a_different_settlement(change):
    row, cash, fact = prior_case()
    n = normalize_prior(verified_scope(row, [fact]), dict(cash, **change))
    assert n["gaps"][0]["code"] == "unmatched_cash_order"
    assert not n["manual_decisions"]


def test_prior_start_period_and_feishu_switch_must_both_allow():
    row, cash, fact = prior_case()
    assert normalize_prior(verified_scope(row, [fact]), cash, 2025)["gaps"][0]["code"] == "unmatched_cash_order"
    row.update(设置="暂停", 生效值=0)
    assert normalize_prior(verified_scope(row, [fact]), cash)["gaps"][0]["code"] == "unmatched_cash_order"
    with pytest.raises(ValueError):
        verified_scope(dict(row, 生效值=1), [fact])
    with pytest.raises(ValueError):
        mp.prior_sales_scope({mp.PRIOR_SALES:row}, {})
    with pytest.raises(ValueError):
        mp.prior_sales_scope({}, {"prior_sales": {"facts":[fact]}})
    with pytest.raises(ValueError):
        verified_scope(row, [fact, fact])
    fact["refs"][1]["order_day"] = "2025-11-06"
    with pytest.raises(ValueError):
        verified_scope(row, [fact])
