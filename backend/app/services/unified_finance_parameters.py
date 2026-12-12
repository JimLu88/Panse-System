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
GROUPS = ("否定疑问", "撤销退款", "拆分金额", "木样识别", "取消状态")
INCOME = ("小红书收入计入利润", "小红书生效日", "小红书截止日")
WINDOW = ("临时消费券起始日", "临时消费券截止日", "临时消费券预估率（%）")
MONEY = "元转分"
RATE = "百分数转百万分比"
DAY = "年月日"
FLAG = "启停"
TEXT = "关键词"
INT = "整数"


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
    if name in cost.RULES or name == INCOME[0]:
        return FLAG
    if name.endswith("（元）"):
        return MONEY
    if name.endswith("（%）"):
        return RATE
    if name.endswith(("起始日", "截止日", "生效日", "日整数")):
        return DAY
    if name.startswith("备注·") or name in GROUPS:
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
    window = dict(start_date=day(WINDOW[0]), end_date=day(WINDOW[1]), estimate_rate=ratio(WINDOW[2]))
    if window["start_date"] > window["end_date"] or Decimal(window["estimate_rate"]) + Decimal(result["fin_platform_handling_rate"]) > 1:
        raise ValueError("临时消费券日期或费率错误")
    words = {k: r["设置"].split("|") for k,r in by_name.items() if r["类型"] == TEXT}
    aliases = {k.split("·",1)[1]: v for k,v in words.items() if k.startswith("备注·")}
    folded = [v.casefold() for entries in aliases.values() for v in entries]
    if len(folded) != len(set(folded)):
        raise ValueError("不同科目出现相同关键词")
    result[KEY] = cost.encode(dict(aliases=aliases, guards={k: words[k] for k in GROUPS},
        window=window, rent=live["房租年额（元）"], rent_start=day("房租生效日"),
        source=spec["source"], url=spec["url"], version=cost.digest(sorted((k,r["设置"],live[k]) for k,r in by_name.items()))))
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


def readback_amounts(observed, result, prefix):
    packed = {}
    datasets = result["datasets"]
    for target, table, columns in (("orders","calculation_02",SUMMARY),("months","calculation_04",MONTH)):
        rows = datasets.get("historical_months",datasets[target]) if target=="months" else datasets[target]
        values = observed[table]
        if len(values)!=len(rows) or len({r["id"] for r in rows})!=len(rows):
            raise ValueError("飞书结果行数或编号不符")
        packed[target] = {}
        for row in rows:
            identity = str(prefix)+":"+row["id"]
            actual = values[identity]
            saved = {}
            for label, key in columns.items():
                v = actual[label]
                if (v is not None and type(v) is not int) or v != row.get(key):
                    raise ValueError("飞书金额与复算不符")
                if target=="months" and observed["calculation_03"][identity][label]!=v:
                    raise ValueError("飞书经营状况与月报不符")
                saved[key] = v
            packed[target][row["id"]] = saved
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
    if not signature or dataset not in ("months","orders"):
        return None
    receipt = store.control(db, f"feishu_amounts:{batch.id}")
    if (receipt is None or store.digest(receipt.payload)!=signature or
            receipt.payload["result_hash"]!=batch.result_hash or receipt.payload["batch_id"]!=batch.id):
        raise ValueError("飞书回传凭证不一致")
    return receipt.payload["datasets"][dataset]
