"""Effective-dated channel recognition. No changes to receipts, costs or legacy orders."""
from __future__ import annotations
import json
from datetime import date

TABLE = "00｜财务参数 · 收入范围"
FIELDS = ("小红书收入计入利润","小红书生效日","小红书截止日")
KEYS = ("fin_xhs_income_enabled","fin_xhs_income_from","fin_xhs_income_until")
DATE_KEY = "fin_verified_channel_order_dates"


def parse_policy(row):
    status = row.get("小红书收入计入利润")
    if status not in ("计入","暂不计入"):
        raise ValueError("小红书收入开关无效")
    start, end = [date.fromisoformat(str(row.get(k))) for k in FIELDS[1:]]
    if start > end:
        raise ValueError("小红书收入起止日倒置")
    return dict(zip(KEYS, ("1" if status=="计入" else "0",start.isoformat(),end.isoformat())))


def deferred(order, params):
    if order.get("platform") != "小红书" or params[FIELDS[0]]:
        return False
    day = int(date.fromisoformat(str(order["order_date"])[:10]).strftime("%Y%m%d"))
    return params[FIELDS[1]] <= day <= params[FIELDS[2]]


def dated_orders(orders, settings, amount):
    evidence = json.loads(settings.get(DATE_KEY) or "[]")
    if not isinstance(evidence, list):
        raise ValueError("订单日期凭据必须为列表")
    by_no = {}
    for item in evidence:
        oid = item["order_no"]
        if not oid or oid in by_no or type(item["paid_cents"]) is not int or item["paid_cents"] <= 0 or not item.get("basis"):
            raise ValueError("重复或无效的订单日期凭据")
        by_no[oid] = item
    for order in orders:
        ev = by_no.get(order.get("order_no"))
        if ev:
            day = date.fromisoformat(ev["order_date"]).isoformat()
            if (order.get("platform") != "小红书" or amount(order.get("paid_amount")) != ev["paid_cents"]
                    or (order.get("order_date") and str(order["order_date"])[:10] != day)):
                raise ValueError("订单日期凭据与原始订单冲突")
            if not order.get("order_date"):
                order = dict(order, order_date=day, date_evidence=ev["basis"])
        yield order


def read_policy(client, base):
    from app.services.unified_finance_feishu import scalar
    path = "/bitable/v1/apps/" + base["app_token"] + "/tables"
    records = client.page_all(path + "/" + base["income_table_id"] + "/records")
    if len(records) != 1:
        raise ValueError("收入参数必须唯一")
    return parse_policy({k:scalar(v) for k,v in records[0]["fields"].items()})
