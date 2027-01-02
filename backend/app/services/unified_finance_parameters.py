"""Single Feishu parameter sheet for shadow batches. Old snapshots remain replayable."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import re

from app.services import unified_finance_cost_policy as cost
from app.services import unified_finance_income_policy as income
from app.services.unified_finance_feishu import scalar, number

TITLE = "00｜财务参数总表"
KEY = "fin_master_controls_v1"
COLS = ("规则", "设置", "类型", "处理说明")
RESULT = "生效值"
PREVIEW = "总表开关试算利润变化"
SPLIT_PRINCIPAL = "清算·历史本金按逐单实收抵扣"
SPLIT_HELP = "同笔混合付款按原表行、订单及唯一足额回款逐单核销。余款继续待核，佣金另核，不新增收入和费用。"
FACTORY_GROUP = "清算·工厂分次实付按已核账单抵扣"
FACTORY_HELP = "只抵原账单逐笔列明的预付和尾款。未付差额保留，逐单分摊另核，付款月不另扣成本。"
FREIGHT_SPLIT = "清算·已确认跨月运费按原账单分抵"
FREIGHT_HELP = "同笔运费按已确认的各月账单合计核销。逐单运单分配另核，保留原订单成本，不在付款月加费用。"
MATERIAL_OFFSET = "清算·榉木采购已抵工厂货款"
MATERIAL_HELP = "仅核对同笔支付宝付款、采购和工厂账单抵扣行。逐单分摊另核，保留原成本，不把材料运费或定金当抵扣。"
RENT_CLEAR = "清算·已确认包含在年租内的付款"
RENT_HELP = "只核同一年度已确认属于全年房租的整组原付款。全年12个月房租已计且付款未超年租时抵销待核款，不增加费用，不推断已付月份或未付余额。"
PHONE_REFUND = "清算·主力号手机账单原路全退"
PHONE_HELP = "仅核已验手机原件的物流待核付款。交易关闭、同商家单号、同账户原路全退且无其他占用时，飞书按两条实际流水核余款。部分退款或其他原件冲突继续待核。"
BALANCE_PAIR = "清算·同账户同笔收支对冲"
PAIR_HELP = "只核对已逐笔验过的原表相邻两行。同秒、流水号配对、备注或支付号相同、余额衔接且无其他占用。无订单的自动售后副本保留。飞书按两条原流水算净额，不认定订单已付。"
DELIVERY_REVIEW = "清算·已核送装原件单列物流待核"
DELIVERY_HELP = "仅限原件、支付宝流水和未确认送装记录一致的旧配件付款。保留原分类，待核首次、追加或退返，不自动扣费或绑定订单。"
SLAB_PAYEES = "采购·岩板收款方全称"
SLAB_HELP = "按账单收款方全称填写，多项用竖线分隔。须有本笔原单和同户已付记录佐证，只列配件待分配，不新增费用或核销。"
OTHER_STORE = "清算·历史其他店全称"
OTHER_STORE_ROW = {"规则": OTHER_STORE, "设置": "淘宝孚格家居", "类型": "关键词",
                   "处理说明": "仅原备注整名匹配、无本店订单且佣金整组实付相符时，分出其他店往来。"}
GROUPS = ("否定疑问", "撤销退款", "拆分金额", "木样识别", "取消状态")
INCOME = ("小红书收入计入利润", "小红书生效日", "小红书截止日")
WINDOW = ("临时消费券起始日", "临时消费券截止日", "临时消费券预估率（%）")
MONEY = "元转分"
RATE = "百分数转百万分比"
DAY = "年月日"
FLAG = "启停"
PRIOR_SALES = "跨期·历史订单分账不重复计销售"
PRIOR_SALES_HELP = "仅凭两份原表同单同日、分账流水逐笔一致且订单早于建账期，保留当期现金，差额另核。"
TEXT = "关键词"
INT = "整数"


# Seeds for upgrading an existing 64-row master. Live batches read these
# from the same authenticated sheet and verify its shape and effective values.
BILL_RULES = {
    "月结·玻璃": ("玻璃","逐单玻璃预估作权重"),
    "月结·五金": ("五金","五金含灯带等，按未覆盖预估分摊"),
    "月结·电力轨道": ("电力轨道","独立电力轨道"),
    "月结·轨道": ("轨道|滑轨","与灯带同时出现时按组合配件"),
    "月结·灯带": ("灯带","仅配合轨道或五金关键词"),
    "月结·岩板": ("岩板","按未核销岩板预估分摊"),
    "月结·不自动分摊": ("定金|预付|押金|退|维修|顺丰|打包|房租|工资|货款结算|仅报价|未付|未结算","排除非月结及未付款"),
    "清算·平台返款": ("超过消费券封顶金额的平台出资合作费用","按业务日归集，不自动当作订单收款"),
    "清算·推广充值": ("万象台","须同时含充值，不直接确认为消耗"),
    "清算·消费券": ("消费券|平台出资合作费用","仅已核对订单的结算明细"),
    "清算·商家承担": ("商家出资","临时全额承担期外的商家实扣标识"),
}
def bill_rules(master):
    return (master or {}).get("bill_rules") or {k:v[0].split("|") for k,v in BILL_RULES.items()}


def cell_ref(tid, fields, label, *, current=False):
    prefix = "CurrentValue" if current else "bitable::$table[" + tid + "]"
    return prefix + ".$field[" + fields[label]["field_id"] + "]"


def expression(tid, fields):
    setting = cell_ref(tid, fields, "设置")
    unit = cell_ref(tid, fields, "类型")
    return (f'IF({unit}="{TEXT}",LEN({setting}),IF({unit}="{FLAG}",'
            f'IF({setting}="启用",1,IF({setting}="暂停",0,-1)),'
            f'ROUND(VALUE({setting})*IF({unit}="{MONEY}",100,IF({unit}="{RATE}",10000,1)),0)))')


def item_expression(tid, fields, items, item_fields):
    rule = cell_ref(items, item_fields, "规则")
    effect = cell_ref(items, item_fields, "本批利润变化")
    cond = cell_ref(tid, fields, "规则", current=True) + "=" + rule
    matching = "bitable::$table[" + tid + "].FILTER(" + cond + ").$field[" + fields[RESULT]["field_id"] + "]"
    return f'IF(COUNTA({matching})=1,IF(SUM({matching})=1,{effect},0),"")'


def unit_for(name):
    if name in cost.RULES or name in (SPLIT_PRINCIPAL, FACTORY_GROUP, FREIGHT_SPLIT, MATERIAL_OFFSET, RENT_CLEAR, PHONE_REFUND, BALANCE_PAIR, DELIVERY_REVIEW, PRIOR_SALES, INCOME[0], '小红书暂停实收时按成本暂计', '错挂安装费按完工月预留'):
        return FLAG
    if name.endswith("（元）"):
        return MONEY
    if name.endswith("（%）"):
        return RATE
    if name.endswith(("起始日", "截止日", "生效日", "日整数")):
        return DAY
    if name.startswith("备注·") or name in GROUPS or name in BILL_RULES or name in (OTHER_STORE, SLAB_PAYEES):
        return TEXT
    return INT


def shape(rows):
    return cost.digest(sorted((r["规则"], r["类型"], r["处理说明"]) for r in rows))


def check(row):
    name = row["规则"]
    unit = unit_for(name)
    value = str(row.get("设置") or "").strip()
    if not value or unit != row["类型"] or value != row["设置"]:
        raise ValueError("参数缺失或单位错误：" + name)
    if unit == TEXT:
        tokens = value.split("|")
        if any(not x.strip() or x != x.strip() for x in tokens) or len(set(tokens)) != len(tokens):
            raise ValueError("关键词为空或重复：" + name)
        if name == SLAB_PAYEES and (row.get("处理说明") != SLAB_HELP or
                any(not re.fullmatch(r"[一-龥A-Za-z0-9]{2,50}(?:\([一-龥A-Za-z0-9*]{2,32}\))?", x)
                    for x in tokens)):
            raise ValueError("请按原账单完整填写岩板收款方")
        if name == OTHER_STORE and any(len(x) < 5 or '畔色' in x or
                                       not re.fullmatch(r'[一-龥A-Za-z0-9]+', x) for x in tokens):
            raise ValueError("须填写完整其他店名称，不能是本店、简称或表达式")
        expected = len(value)
    elif unit == FLAG:
        expected = {"启用": 1, "暂停": 0}[value]
    else:
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            raise ValueError("无效参数：" + name)
        if unit == DAY:
            if len(value) != 8:
                raise ValueError("日期应为八位：" + name)
            date.fromisoformat(value)
        expected = Decimal(value) * {MONEY: 100, RATE: 10000}.get(unit, 1)
        if unit == RATE and expected > 1000000:
            raise ValueError("费率超过100%")
    effective = number(row.get(RESULT))
    if effective != expected:
        raise ValueError("飞书参数公式未完成或精度不符：" + name)
    return effective


def material_scope(rows, spec):
    rule = rows.get(MATERIAL_OFFSET)
    if rule is None and "material_offset_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != MATERIAL_HELP:
        raise ValueError("缺材料抵扣开关或说明不符")
    digest, keys = _receipt_keys(spec.get("material_offset_documents"), "材料抵扣")
    return dict(material_offset_digest=digest, material_offset_keys=keys if check(rule) else [])


def plan_material_offsets(rows, spec, proof):
    """Append once. A missing or stale formula result must not activate the rule."""
    old = [r for r in rows if r["规则"] != MATERIAL_OFFSET]
    if (not old or "material_offset_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("材料抵扣原参数范围不符")
    for row in rows:
        check(row)
    _receipt_keys(proof, "材料抵扣")
    if len(old) == len(rows):
        return dict(append={"规则": MATERIAL_OFFSET, "设置": "启用", "类型": FLAG, "处理说明": MATERIAL_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "material_offset_documents": proof}
    material_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def freight_scope(rows, spec):
    rule = rows.get(FREIGHT_SPLIT)
    if rule is None and "freight_split_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != FREIGHT_HELP:
        raise ValueError("缺跨月运费开关或说明不符")
    digest, keys = _receipt_keys(spec.get("freight_split_documents"), "跨月运费")
    return dict(freight_split_digest=digest, freight_split_keys=keys if check(rule) else [])


def plan_freight_splits(rows, spec, proof):
    """Append once. A missing or stale formula result must not activate the rule."""
    old = [r for r in rows if r["规则"] != FREIGHT_SPLIT]
    if (not old or "freight_split_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("跨月运费原参数范围不符")
    for row in rows:
        check(row)
    _receipt_keys(proof, "跨月运费")
    if len(old) == len(rows):
        return dict(append={"规则": FREIGHT_SPLIT, "设置": "启用", "类型": FLAG, "处理说明": FREIGHT_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "freight_split_documents": proof}
    freight_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def factory_scope(rows, spec):
    rule = rows.get(FACTORY_GROUP)
    if rule is None and "factory_group_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != FACTORY_HELP:
        raise ValueError("缺工厂分次实付开关或说明不符")
    digest, keys = _receipt_keys(spec.get("factory_group_documents"), "工厂分次实付")
    facts = spec["factory_group_documents"]["facts"]
    if any(not isinstance(f.get("group"), dict) for f in facts):
        raise ValueError("缺工厂分次实付的原单明细")
    return dict(factory_group_digest=digest, factory_groups=facts if check(rule) else [])


def plan_factory_groups(rows, spec, proof):
    """Append once. A missing or stale formula result must not activate the rule."""
    old = [r for r in rows if r["规则"] != FACTORY_GROUP]
    if (not old or "factory_group_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("工厂分次实付原参数范围不符")
    for row in rows:
        check(row)
    _receipt_keys(proof, "工厂分次实付")
    if len(old) == len(rows):
        return dict(append={"规则": FACTORY_GROUP, "设置": "启用", "类型": FLAG, "处理说明": FACTORY_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "factory_group_documents": proof}
    factory_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def historical_split_scope(rows, spec):
    rule = rows.get(SPLIT_PRINCIPAL)
    if rule is None and "historical_split_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != SPLIT_HELP:
        raise ValueError("缺历史本金分行核销开关或说明不符")
    digest, keys = _receipt_keys(spec.get("historical_split_documents"), "历史本金分行核销")
    return dict(historical_split_digest=digest, historical_split_keys=keys if check(rule) else [])


def plan_historical_splits(rows, spec, proof):
    """Append once. A missing or stale formula result must not activate the rule."""
    old = [r for r in rows if r["规则"] != SPLIT_PRINCIPAL]
    if (not old or "historical_split_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("历史本金分行核销原参数范围不符")
    for row in rows:
        check(row)
    _receipt_keys(proof, "历史本金分行核销")
    if len(old) == len(rows):
        return dict(append={"规则": SPLIT_PRINCIPAL, "设置": "启用", "类型": FLAG, "处理说明": SPLIT_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "historical_split_documents": proof}
    historical_split_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def rent_scope(rows, spec):
    rule = rows.get(RENT_CLEAR)
    if rule is None and "rent_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != RENT_HELP:
        raise ValueError("年租付款核对开关或说明有变")
    digest, keys = _receipt_keys(spec.get("rent_documents"), "年租付款")
    return dict(rent_receipt_digest=digest, rent_receipt_keys=keys if check(rule) else [])


def plan_rent_receipts(rows, spec, proof):
    old = [r for r in rows if r["规则"] != RENT_CLEAR]
    if (not old or "rent_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("年租原参数范围不符")
    for row in rows:
        check(row)
    _receipt_keys(proof, "年租付款")
    if len(old) == len(rows):
        return dict(append={"规则": RENT_CLEAR, "设置": "启用", "类型": FLAG, "处理说明": RENT_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "rent_documents": proof}
    rent_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def phone_refund_scope(rows, spec):
    rule = rows.get(PHONE_REFUND)
    if rule is None and "phone_refund_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != PHONE_HELP:
        raise ValueError("手机退款开关缺失或说明有变")
    proof = spec.get("phone_refund_documents")
    digest, _ = _receipt_keys(proof, "手机退款")
    lines = set()
    for fact in proof["facts"]:
        if len(fact["documents"]) != 1 or not isinstance(fact.get("lines"), list) or len(fact["lines"]) != 2:
            raise ValueError("手机退款原件行不全")
        for line in fact["lines"]:
            key = (fact["documents"][0], line)
            if type(line) is not int or line <= 0 or key in lines:
                raise ValueError("手机退款原件行重复或缺失")
            lines.add(key)
    return dict(phone_refund_digest=digest, phone_refund_facts=proof["facts"] if check(rule) else [])


def plan_phone_refunds(rows, spec, proof):
    old = [row for row in rows if row["规则"] != PHONE_REFUND]
    if (not old or "phone_refund_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("手机退款原参数范围不符")
    for row in rows:
        check(row)
    add = {"规则": PHONE_REFUND, "设置": "启用", "类型": FLAG, "处理说明": PHONE_HELP}
    candidate = {**spec, "shape": shape(rows), "phone_refund_documents": proof}
    if len(old) == len(rows):
        phone_refund_scope({PHONE_REFUND: dict(add, 生效值=1)}, candidate)
        return dict(append=add, verified_spec=None)
    phone_refund_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def balance_pair_scope(rows, spec):
    rule = rows.get(BALANCE_PAIR)
    if rule is None and "balance_pair_documents" not in spec:
        return {}
    if not rule or rule.get("处理说明") != PAIR_HELP:
        raise ValueError("同笔收支开关缺失或说明有变")
    digest, keys = _receipt_keys(spec.get("balance_pair_documents"), "同笔收支")
    return dict(balance_pair_digest=digest, balance_pair_keys=keys if check(rule) else [])


def plan_balance_pairs(rows, spec, proof):
    _receipt_keys(proof, "同笔收支")
    old = [r for r in rows if r["规则"] != BALANCE_PAIR]
    if (not old or "balance_pair_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("同笔收支原参数范围不符")
    for row in rows:
        check(row)
    if len(old) == len(rows):
        return dict(append={"规则": BALANCE_PAIR, "设置": "启用", "类型": FLAG, "处理说明": PAIR_HELP},
                    verified_spec=None)
    candidate = {**spec, "shape": shape(rows), "balance_pair_documents": proof}
    balance_pair_scope({r["规则"]:r for r in rows}, candidate)
    return dict(append=None, verified_spec=candidate)


def delivery_scope(rows, spec):
    row = rows.get(DELIVERY_REVIEW)
    if row is None and "delivery_documents" not in spec:
        return {}
    if not row or row.get("处理说明") != DELIVERY_HELP:
        raise ValueError("缺送装核对开关或说明不符")
    digest, keys = _receipt_keys(spec.get("delivery_documents"), "送装")
    return dict(delivery_document_digest=digest, delivery_payment_keys=keys if check(row) else [])


def plan_delivery_review(rows, spec, proof):
    """Prepare the additive switch. Only its formula readback can enable it."""
    _receipt_keys(proof, "送装")
    old = [r for r in rows if r["规则"] != DELIVERY_REVIEW]
    if (not old or "delivery_documents" in spec or shape(old) != spec["shape"]
            or len({r["规则"] for r in rows}) != len(rows)):
        raise ValueError("原参数范围或送装记录不符")
    for row in rows:
        check(row)
    target = {"规则": DELIVERY_REVIEW, "设置": "启用", "类型": FLAG, "处理说明": DELIVERY_HELP}
    if len(old) == len(rows):
        return dict(append=target, verified_spec=None)
    spec = {**spec, "shape": shape(rows), "delivery_documents": proof}
    delivery_scope({r["规则"]:r for r in rows}, spec)
    return dict(append=None, verified_spec=spec)


def slab_scope(spec):
    digest, keys = _receipt_keys(spec.get("slab_documents"), "岩板")
    return dict(slab_document_digest=digest, slab_payment_keys=keys)


def _receipt_keys(proof, purpose):
    """Only reviewed source documents can support a classification, never an allocation."""
    if not isinstance(proof, dict) or not isinstance(proof.get("facts"), list) or not proof["facts"]:
        raise ValueError(f"缺{purpose}原单范围")
    facts = proof["facts"]
    if cost.digest(facts) != proof.get("digest"):
        raise ValueError(f"{purpose}单据已变化")
    seen = set()
    for fact in facts:
        if (not isinstance(fact, dict) or not isinstance(fact.get("payment"), str)
                or not re.fullmatch("[0-9a-f]{64}", fact["payment"]) or fact["payment"] in seen
                or not isinstance(fact.get("documents"), list) or not fact["documents"]
                or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v)
                       for v in fact["documents"])):
            raise ValueError(f"{purpose}原单或流水无效或重复")
        seen.add(fact["payment"])
    return proof["digest"], sorted(seen)


def plan_slab_payees(rows, spec, names, proof):
    """Add one editable parameter only after an authenticated read of the original shape."""
    slab_scope({"slab_documents": proof})
    if "slab_documents" in spec or not isinstance(names, (list, tuple)):
        raise ValueError("原核验范围已存在或收款方不完整")
    old = [r for r in rows if r["规则"] != SLAB_PAYEES]
    new = [r for r in rows if r["规则"] == SLAB_PAYEES]
    if (not old or len({r["规则"] for r in rows}) != len(rows)
            or shape(old) != spec["shape"] or not names or any("|" in name for name in names)):
        raise ValueError("原参数范围或岩板收款方不符")
    for row in rows:
        check(row)
    setting = "|".join(sorted(names))
    target = {"规则": SLAB_PAYEES, "设置": setting, "处理说明": SLAB_HELP, "类型": TEXT}
    check({**target, RESULT: len(setting)})
    if not new:
        return dict(append=target, verified_spec=None)
    if any(new[0][k] != v for k, v in target.items()):
        raise ValueError("岩板收款方与核验范围不符")
    return dict(append=None, verified_spec={**spec, "shape": shape(rows), "slab_documents": proof})


def plan_store_scope(rows, spec):
    """Prepare an additive migration from a verified master, never mutate the live sheet.

    The new shape is installed only after re-reading the real formula row.
    An interrupted run cannot bless other changes or append a second row.
    """
    target = [r for r in rows if r['规则'] == OTHER_STORE]
    original = [r for r in rows if r['规则'] != OTHER_STORE]
    if (len(target) > 1 or len({r['规则'] for r in original}) != len(original)
            or not original or shape(original) != spec['shape']):
        raise ValueError("原参数表范围改变，停止升级")
    for row in original:
        check(row)
    if not target:
        return dict(append=dict(OTHER_STORE_ROW), verified_spec=None)
    check(target[0])
    if any(target[0][k] != v for k, v in OTHER_STORE_ROW.items()):
        raise ValueError("其他店归属参数与本次升级不符")
    return dict(append=None, verified_spec={**spec, "shape": shape(rows)})


def plan_coupon_history(rows, spec, proof):
    """Resume only the missing official windows. Verify Feishu results before activation."""
    original = [row for row in rows if not row["规则"].startswith("历史全资券·")]
    by_name = {row["规则"]: row for row in rows}
    if (len(by_name) != len(rows) or not original or
            spec.get("coupon_history", proof) != proof or
            shape(rows if "coupon_history" in spec else original) != spec["shape"]):
        raise ValueError("原参数表或凭证范围改变，停止升级")
    live = {k: check(r) for k, r in by_name.items()}
    primary = dict(start_date=date.fromisoformat(str(live[WINDOW[0]])).isoformat(),
                   end_date=date.fromisoformat(str(live[WINDOW[1]])).isoformat(),
                   estimate_rate=str(Decimal(live[WINDOW[2]]).scaleb(-6)))
    expected = {}
    for index, pair in enumerate(proof["scope"]["verified_intervals"], 1):
        for suffix, day in zip(("起始日", "截止日"), pair, strict=True):
            name = f"历史全资券·{index:02}{suffix}"
            setting = date.fromisoformat(day).strftime("%Y%m%d")
            expected[name] = {"规则": name, "设置": setting, "类型": DAY,
                              "处理说明": "含当天，按淘宝付款日匹配已核实的券费及退回，不套用临时预估率"}
    missing = []
    for name, expected_row in expected.items():
        if name not in by_name:
            missing.append(expected_row)
            by_name[name] = {**expected_row, RESULT: int(expected_row["设置"])}
        elif any(by_name[name].get(k) != v for k, v in expected_row.items()):
            raise ValueError("历史全资券日期或说明被修改")
    candidate = {**spec, "shape": shape(rows), "coupon_history": proof}
    coupon_history(by_name, candidate, primary)
    return dict(append=missing, verified_spec=None if missing else candidate)


def coupon_history(by_name, spec, primary):
    """Only an authenticated master plus the matching official statement set can opt in."""
    proof = spec.get("coupon_history")
    names = {k for k in by_name if k.startswith("历史全资券·")}
    if proof is None and not names:
        return {}
    if not isinstance(proof, dict) or not names:
        raise ValueError("缺历史全资券参数或付款名录")
    scope = proof["scope"]
    if (cost.digest(scope) != proof["digest"] or not scope.get("documents") or not scope.get("orders")
            or not scope.get("verified_intervals") or len(set(scope["documents"])) != len(scope["documents"])):
        raise ValueError("历史券费原件清单有变")
    if not all(re.fullmatch("[0-9a-f]{64}", x) for x in [*scope["documents"], scope["fee_screen_sha256"]]):
        raise ValueError("缺少官方扣费依据")
    from app.services.dated_coupon_cost import validate_windows
    windows = []
    for i in range(1, len(names)//2 + 1):
        prefix = f"历史全资券·{i:02}"
        pair = [prefix + tail for tail in ("起始日", "截止日")]
        if not set(pair) <= names:
            raise ValueError("历史全资券参数缺行")
        windows.append([date.fromisoformat(str(check(by_name[k]))).isoformat() for k in pair])
    if len(names) != 2 * len(windows) or windows != scope["verified_intervals"]:
        raise ValueError("历史全资券区间与店铺凭证不符")
    validate_windows([dict(primary, mode="full")] + [
        dict(start_date=a, end_date=b, mode="full", estimate_rate="0") for a,b in windows])
    history = {}
    used = set()
    for oid, fact in scope["orders"].items():
        paid = date.fromisoformat(fact["payment_day"]).isoformat()
        matching = [(a,b) for a,b in windows if a <= paid <= b]
        if len(matching) != 1 or not fact["lines"] or not oid:
            raise ValueError("付款日或扣费清单不符合全资期")
        for key, day, debit, credit in fact["lines"]:
            if (key in used or not re.fullmatch(r"order_settlements:[1-9][0-9]*", key) or
                    not all(type(n) is int and n >= 0 for n in (debit, credit)) or
                    (debit > 0) == (credit > 0) or date.fromisoformat(day).isoformat() < paid):
                raise ValueError("消费券凭证重复、早于付款或金额无效")
            used.add(key)
        history[oid] = dict(fact, start=matching[0][0], end=matching[0][1])
    return {"coupon_history":history, "coupon_history_digest":proof["digest"]}


def prior_sales_scope(by_name, spec):
    """Verified historical order dates are evidence, not revenue adjustments."""
    proof = spec.get("prior_sales")
    if proof is None and PRIOR_SALES not in by_name:
        return {}
    row = by_name.get(PRIOR_SALES)
    if not isinstance(proof, dict) or not row or row.get("处理说明") != PRIOR_SALES_HELP:
        raise ValueError("跨期分账缺少总表开关或核验范围")
    enabled = check(row)
    facts = proof.get("facts")
    if not isinstance(facts, list) or not facts or cost.digest(facts) != proof.get("digest"):
        raise ValueError("跨期订单原件或分账流水有变化")
    matched = {}
    txs = set()
    for fact in facts:
        flow = fact["flow_id"]
        day = date.fromisoformat(fact["order_day"])
        posted = date.fromisoformat(fact["cash_day"])
        refs = fact["refs"]
        tx = fact["transaction_digest"]
        if (type(flow) is not int or flow <= 0 or str(flow) in matched
                or not re.fullmatch(r"[0-9]{12,30}", fact["order_no"])
                or day >= posted or tx in txs or not re.fullmatch("[0-9a-f]{64}", tx)
                or type(fact["amount_cents"]) is not int or fact["amount_cents"] <= 0
                or fact["transaction_type"] not in ("分账", "交易分账")
                or len({r["sha256"] for r in refs}) < 2
                or any(not re.fullmatch("[0-9a-f]{64}", r["sha256"])
                       or not r["sheet"] or type(r["row"]) is not int or r["row"] <= 0
                       or r["order_day"] != fact["order_day"] or r["order_no"] != fact["order_no"]
                       for r in refs)):
            raise ValueError("历史订单、日期或分账凭据不唯一")
        matched[str(flow)] = fact
        txs.add(tx)
    return {"prior_sales_digest": proof["digest"], "prior_sales": matched if enabled else {}}


def prior_split_receipt(master, flow, event, first_year):
    fact = (master or {}).get("prior_sales", {}).get(str(flow.get("id")))
    if not fact:
        return None
    oid = fact["order_no"]
    tx = flow.get("transaction_no")
    if (flow.get("account") != "企业号" or flow.get("reconciliation_type") != "customer_payment"
            or event.get("kind") != "unclassified" or event.get("date") != fact["cash_day"]
            or not fact["order_day"] < f"{first_year:04d}-01-01" <= event["date"]
            or flow.get("transaction_type") != fact["transaction_type"]
            or flow.get("platform_order_no") != oid or flow.get("related_order_no") != "T200P" + oid
            or not tx or not tx.startswith(fact["order_day"].replace("-", ""))
            or cost.digest(tx) != fact["transaction_digest"]
            or event["amount_cents"] != fact["amount_cents"]):
        return None
    return fact


def parse(rows, items, spec):
    by_name = {r["规则"]: r for r in rows}
    if len(by_name) != len(rows) or shape(rows) != spec["shape"]:
        raise ValueError("参数表缺行、重复或说明改变")
    live = {k: check(r) for k, r in by_name.items()}
    def day(k):
        return date.fromisoformat(str(live[k])).isoformat()
    def ratio(k):
        return format(Decimal(live[k]).scaleb(-6).normalize(), "f")
    projected = []
    for k in spec["cost_names"]:
        row = by_name[k]
        kind = row["类型"]
        value = str(live[k])
        if kind == MONEY:
            value = format(Decimal(live[k]).scaleb(-2), ".2f")
        if kind == RATE:
            value = format(Decimal(live[k]).scaleb(-4).normalize(), "f")
        if kind == DAY and k in cost.FEE_FIELDS:
            value = day(k)
            # The archived ISO-format settings and the editable eight-digit
            # master have different instructions for the same calendar date.
            if row["处理说明"] == "含当天，填写八位年月日":
                row = {**row, "处理说明": cost.FEE_FIELDS[k][2]}
        if kind == FLAG:
            value = "启用" if live[k] else "暂停"
        projected.append({**row, "设置": value})
    cost.verify_projection(items, spec["coverage_manifest"])
    for item in items:
        expected = Decimal(str(item["本批利润变化"])) if live[item["规则"]] else Decimal(0)
        if item.get(PREVIEW) is None or Decimal(str(item[PREVIEW])) != expected:
            raise ValueError("逐单核定未跟随总表开关")
    result = cost.parse_fees([r for r in projected if r["规则"] in cost.FEE_FIELDS])
    result.update(cost.parse([r for r in projected if r["规则"] not in cost.FEE_FIELDS], items, spec["manifest"]))
    result.update(income.parse_policy({INCOME[0]: "计入" if live[INCOME[0]] else "暂不计入",
                                       INCOME[1]: day(INCOME[1]), INCOME[2]: day(INCOME[2])}))
    if "小红书暂停实收时按成本暂计" in live:
        result["fin_xhs_cost_parity"] = str(live["小红书暂停实收时按成本暂计"])
    if "错挂安装费按完工月预留" in live:
        result["fin_install_service_period"] = str(live["错挂安装费按完工月预留"])
    window = dict(start_date=day(WINDOW[0]), end_date=day(WINDOW[1]), estimate_rate=ratio(WINDOW[2]))
    if window["start_date"] > window["end_date"] or Decimal(window["estimate_rate"]) + Decimal(result["fin_platform_handling_rate"]) > 1:
        raise ValueError("临时消费券日期或费率错误")
    words = {k: r["设置"].split("|") for k,r in by_name.items() if r["类型"] == TEXT}
    bill = {k:words[k] for k in BILL_RULES if k in words}
    if bill and set(bill) != set(BILL_RULES):
        raise ValueError("缺少月结或消费券参数")
    terms = [w for k,values in bill.items() if k.startswith("月结·") for w in values]
    if len(terms) != len(set(terms)):
        raise ValueError("月结用途重复")
    aliases = {k.split("·",1)[1]: v for k,v in words.items() if k.startswith("备注·")}
    folded = [v.casefold() for entries in aliases.values() for v in entries]
    if len(folded) != len(set(folded)):
        raise ValueError("不同科目出现相同关键词")
    scope = {"external_store_names": words[OTHER_STORE]} if OTHER_STORE in words else {}
    if (SLAB_PAYEES in words) != ("slab_documents" in spec):
        raise ValueError("岩板参数与原单范围不一致")
    if SLAB_PAYEES in words:
        scope.update(slab_scope(spec))
        scope["slab_payees"] = words[SLAB_PAYEES]
    scope.update(historical_split_scope(by_name, spec))
    scope.update(factory_scope(by_name, spec))
    scope.update(freight_scope(by_name, spec))
    scope.update(material_scope(by_name, spec))
    scope.update(rent_scope(by_name, spec))
    scope.update(phone_refund_scope(by_name, spec))
    scope.update(balance_pair_scope(by_name, spec))
    scope.update(delivery_scope(by_name, spec))
    scope.update(coupon_history(by_name, spec, window))
    scope.update(prior_sales_scope(by_name, spec))
    version_rows = sorted((k, r["设置"], live[k]) for k, r in by_name.items())
    if "historical_split_digest" in scope:
        version_rows.append(("historical_split_digest", scope["historical_split_digest"], 1))
    if "factory_group_digest" in scope:
        version_rows.append(("factory_group_digest", scope["factory_group_digest"], 1))
    if "freight_split_digest" in scope:
        version_rows.append(("freight_split_digest", scope["freight_split_digest"], 1))
    if "material_offset_digest" in scope:
        version_rows.append(("material_offset_digest", scope["material_offset_digest"], 1))
    if "rent_receipt_digest" in scope:
        version_rows.append(("rent_receipt_digest", scope["rent_receipt_digest"], 1))
    if "phone_refund_digest" in scope:
        version_rows.append(("phone_refund_digest", scope["phone_refund_digest"], 1))
    if "balance_pair_digest" in scope:
        version_rows.append(("balance_pair_digest", scope["balance_pair_digest"], 1))
    if "delivery_document_digest" in scope:
        version_rows.append(("delivery_document_digest", scope["delivery_document_digest"], 1))
    if "slab_document_digest" in scope:
        version_rows.append(("slab_document_digest", scope["slab_document_digest"], 1))
    if "prior_sales_digest" in scope:
        version_rows.append(("prior_sales_digest", scope["prior_sales_digest"], 1))
    if "coupon_history_digest" in scope:
        version_rows.append(("coupon_history_digest", scope["coupon_history_digest"], 1))
    result[KEY] = cost.encode(dict(**scope, **({"bill_rules":bill} if bill else {}), aliases=aliases, guards={k: words[k] for k in GROUPS},
        window=window, rent=live["房租年额（元）"], rent_start=day("房租生效日"),
        source=spec["source"], url=spec["url"], version=cost.digest(version_rows)))
    return result


def read_master(client, base, spec):
    path = "/bitable/v1/apps/" + base["app_token"] + "/tables/"
    def fetch(tid, suffix):
        return client.page_all(path + tid + "/" + suffix)
    def fields(tid):
        return {f["field_name"]: f for f in fetch(tid, "fields")}
    def rows(tid):
        return [{k: scalar(v) for k,v in x["fields"].items()} for x in fetch(tid, "records")]
    master, items = spec["table"], spec["items"]
    mf, it = fields(master), fields(items)
    for f, expr in ((mf[RESULT], expression(master, mf)), (it[PREVIEW], item_expression(master, mf, items, it))):
        if f["type"] != 20 or f["property"]["formula_expression"] != expr:
            raise ValueError("飞书总表公式或绑定已变，暂缓发布")
    return parse(rows(master), rows(items), spec)


# Feishu's final read, not recomputed or inferred from the displayed totals.
# Keep small immutable rows outside the queue/JSON status payload.
SUMMARY = {"原收入分":"gross_cents","退款分":"refund_cents","收入分":"revenue_cents",
           "成本分":"cost_cents","利润分":"profit_cents","房租分":"rent_cents",
           "实账分":"confirmed_cents","保守预留分":"estimated_cents"}
MONTH = {**SUMMARY,"订单成本分":"order_cost_cents","期间费用分":"period_cost_cents",
         "固定费用分":"fixed_cost_cents","未备注待核支出分":"unremarked_reserve_cents",
         "最保守利润分":"conservative_profit_cents","常规核算利润分":"aligned_profit_cents"}


def month_ranges(months):
    """Return only contiguous intervals. Unavailable months never imply zero."""
    by_month = {row['month']:row for row in months}
    for label in by_month:
        if not isinstance(label,str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])",label):
            raise ValueError('财务月份格式不正确')
    if len(by_month)!=len(months):
        raise ValueError('重复财务月份')
    for start in sorted(by_month):
        group = []
        for num in range(int(start[5:7]),13):
            end = f"{start[:4]}-{num:02d}"
            if end not in by_month:
                break
            group.append(by_month[end])
            yield start, end, list(group)


def readback_amounts(observed, result, prefix):
    packed = {}
    datasets = result["datasets"]
    for target, table, columns in (("orders","calculation_02",SUMMARY),("months","calculation_04",MONTH)):
        rows = datasets.get("historical_months",datasets[target]) if target=="months" else datasets[target]
        values = observed[table]
        if len(values)!=len(rows) or len({r["id"] for r in rows})!=len(rows):
            raise ValueError("飞书结果行数或编号不符")
        if target=="months" and set(observed["calculation_03"])!=set(values):
            raise ValueError("经营状况与月报的月份集合不一致")
        packed[target] = {}
        for row in rows:
            identity = str(prefix)+":"+row["id"]
            actual = values[identity]
            saved = {}
            for label, key in columns.items():
                v = actual[label]
                if (v is not None and type(v) is not int) or v != row.get(key):
                    raise ValueError("飞书金额与复算不符")
                if target=="months":
                    other=observed["calculation_03"][identity][label]
                    if type(other) is not type(v) or other!=v:
                        raise ValueError("飞书经营状况与月报不符")
                saved[key] = v
            packed[target][row["id"]] = saved
    if "coupon_clearing" in datasets:
        if "calculation_15" not in observed or (datasets["coupon_clearing"] and "calculation_14" not in observed):
            raise ValueError("新批次缺少区间或消费券回传")
        values = observed.get("calculation_14",{})
        coupons = {}
        for item in datasets["coupon_clearing"]:
            got = values[str(prefix)+":"+item["id"]]
            data = {"coupon_clearing_cents":got["待清算分"],"merchant_cents":got["商家实扣分"],
                    "platform_credit_cents":got["未归单返款分"]}
            if any(type(v) is not int or item.get(k)!=v for k,v in data.items()):
                raise ValueError("消费券清算与独立复核不符")
            if item.get("history") and (type(got.get("历史全资核对分")) is not int
                    or got["历史全资核对分"] != data["merchant_cents"]):
                raise ValueError("历史全资券核对不符")
            coupons[item["id"]]=data
        if len(values)!=len(coupons) or len(coupons)!=len(datasets["coupon_clearing"]):
            raise ValueError("消费券记录重复或缺少")
        packed["coupon_clearing"]=coupons
    if "calculation_15" in observed:
        ranges = {}
        for first,last,group in month_ranges(rows):
            key = first + "~" + last
            rec = observed["calculation_15"][str(prefix)+":"+key]
            if type(rec["覆盖月数"]) is not int or rec["覆盖月数"] != len(group):
                raise ValueError("区间月数不符")
            ranges[key] = {}
            for label,column in MONTH.items():
                values = [m.get(column) for m in group]
                total = sum(values) if all(type(v) is int for v in values) else None
                if type(rec[label]) is not type(total) or rec[label] != total:
                    raise ValueError("区间合计不符")
                ranges[key][column] = rec[label]
        if len(ranges)!=len(observed["calculation_15"]):
            raise ValueError("区间重复或缺少")
        packed['ranges']=ranges
    if "cash_bridge" in datasets:
        from app.services.unified_finance_bridge import readback
        packed.update(readback(observed,datasets,prefix))
    return packed


def persist_amounts(db, batch, amounts):
    from app.services import unified_finance_store as store
    from app.models.unified_finance import UnifiedFinanceControl
    key = f"feishu_amounts:{batch.id}"
    payload = {"batch_id":batch.id, "result_hash":batch.result_hash, "datasets":amounts}
    old = store.control(db,key,lock=True)
    if old is None:
        db.add(UnifiedFinanceControl(key=key, revision=1, payload=payload))
        db.flush()
    elif old.payload!=payload:
        raise ValueError("同批飞书回读不能覆盖")
    return store.digest(payload)


def returned_rows(db,batch,dataset):
    from app.services import unified_finance_store as store
    signature = (batch.verification or {}).get("feishu_amounts_hash")
    from app.services.unified_finance_bridge import RETURNS
    if not signature or dataset not in ("months","orders","ranges","coupon_clearing",*RETURNS):
        return None
    receipt = store.control(db, f"feishu_amounts:{batch.id}")
    if (receipt is None or store.digest(receipt.payload)!=signature or
            receipt.payload["result_hash"]!=batch.result_hash or receipt.payload["batch_id"]!=batch.id):
        raise ValueError("飞书回传凭证不一致")
    if dataset in RETURNS:
        if batch.source_manifest.get("feishu_cash_contract")==1 and dataset in batch.source_manifest["counts"]:
            return receipt.payload["datasets"][dataset]
        return None
    if dataset in ("ranges","coupon_clearing"):
        return receipt.payload["datasets"].get(dataset)
    return receipt.payload["datasets"][dataset]
