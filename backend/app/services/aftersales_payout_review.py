"""售后月度提醒的凭证核对。只核对应付、实付与有凭据的立减，不写损益。"""
from collections import Counter, defaultdict
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from app.models.aftersales_payment import AfterSalesPaymentLink as Link
from app.models.exception import DataException
from app.models.finance import AlipayFlow as Flow, WanshifuOrder as Service
from app.models.marketing import AfterSales as Case, DailyOperation
from app.models.order import Order, PartPurchase
from app.models.prepay_ledger import PrepayLedger
from app.models.supplier_bill import SupplierBillPayment
from app.services.aftersales_payment_link_service import managed_amount_field


def _local(ts):
    zone = ZoneInfo("Asia/Shanghai")
    return ts.astimezone(zone) if ts.tzinfo else ts.replace(tzinfo=zone)


def _day(ts):
    return _local(ts).date()


def _fee(a):
    # 老导入的直接赔付含退款和保证金镜像。只有关联账维护的该字段才代表独立付款。
    return sum((x or Decimal(0)) for x in (
        a.compensation_fee, a.good_review_refund, a.second_visit_fee, a.return_pack_freight,
        a.direct_compensation if a.payment_link_managed else None))


def _refund_only(a, order, amount, flows):
    """原交易一收一退，平台分账单独保留。只排除有明确零赔付的全退。"""
    if not (order and order.status in ("closed", "cancelled") and a.status == "已完成"
            and not a.payment_link_managed and a.direct_compensation == 0
            and order.compensation_total == 0 and a.compensation_fee == amount > 0
            and order.paid_amount == order.refund_amount == amount
            and order.refund_date == a.processed_at and a.processed_at):
        return False
    legs = []
    for f in flows:
        if (f.account != "企业号" or f.platform_order_no != order.order_no
                or not f.transaction_time or f.transaction_no != a.alipay_flow_no):
            return False
        if f.transaction_type == "交易分账" and f.reconciliation_type == "platform_fee":
            continue
        if f.reconciliation_type == "refund" and _day(f.transaction_time) != a.processed_at:
            return False
        if f.reconciliation_type == "customer_payment" and _day(f.transaction_time) > a.processed_at:
            return False
        legs.append((f.transaction_type, f.reconciliation_type, f.amount))
    return len(legs) == 2 and set(legs) == {
        ("交易付款", "customer_payment", amount), ("交易退款", "refund", -amount)}


def _repair_receipts(db, cases):
    """只读已归档的独立流水复核凭据。工单金额或异常关闭状态本身均不能证明付款。"""
    ids = {a.id for a in cases if a.second_visit_fee and not a.alipay_flow_no}
    result = defaultdict(list)
    if not ids:
        return result
    stmt = select(DataException).where(
        DataException.exception_type == "finance_flow_review", DataException.source_table == "alipay_flows",
        DataException.status == "resolved", DataException.context["wsf_separate"].is_not(None))
    for e in db.scalars(stmt):
        section = e.context.get("wsf_separate") if isinstance(e.context, dict) else None
        if not isinstance(section, dict):
            continue
        r, p = section.get("receipt"), section.get("proof")
        if not isinstance(r, dict) or not isinstance(p, dict):
            continue
        if (not all(type(r.get(k)) is int and r[k] > 0 for k in
                    ("case_id", "flow", "service_id", "order", "paid", "gross", "row", "phone_line"))
                or type(r.get("discount")) is not int or r["discount"] < 0
                or r["case_id"] not in ids or not isinstance(r.get("tx"), str) or not r["tx"]
                or not isinstance(p.get("ticket"), str) or not p["ticket"]
                or not all(isinstance(r.get(k), str) and re.fullmatch("[0-9a-f]{64}", r[k])
                           for k in ("archive_sha", "statement_row_sha", "phone_sha"))):
            continue
        if (e.source_pk == str(r["flow"]) and e.id == p.get("eid") == r.get("verified_flow_review")
                and p.get("fid") == r["flow"] and p.get("oid") == r["order"]
                and p.get("wid") == r["service_id"] and p.get("paid") == r["paid"]
                and p.get("gross") == r["gross"] == r["paid"] + r["discount"]
                and p.get("sheet") == r["archive_sha"] and p.get("rownum") == r["row"]):
            result[r["case_id"]].append(dict(r, ticket=p["ticket"]))
    return result


def _repair_ok(a, o, amount, r, w, f):
    return (o and w and not a.payment_link_managed and a.status == "已完成"
            and o.refund_amount == 0 and o.id == r["order"] and o.status == "signed"
            and w.service_type == "家具|维修" and w.match_method == "manual" and w.status == "交易成功"
            and w.matched_order_no == o.order_no and w.wsf_order_no == r["ticket"]
            and all(re.search(r"(?<![A-Za-z0-9])" + re.escape(w.wsf_order_no) + r"(?![A-Za-z0-9])", s or "")
                    for s in (a.remark, o.remark))
            and w.net_amount == a.second_visit_fee == amount and amount * 100 == r["gross"]
            and w.finished_time and _day(w.finished_time) == a.processed_at
            and f.id == r["flow"] and f.transaction_no == r["tx"] and f.account == "主力号"
            and f.counterparty in ("万师傅", "闪装家居") and f.amount * -100 == r["paid"]
            and _local(f.transaction_time).isoformat() == r.get("paid_at")
            and f.reconciliation_type in {"logistics", "aftersales", "service_pending"}
            and f.reconciliation_status == "open")


def _direct_ok(a, o, amount, f, links):
    if (not o or not f.account or f.amount != -amount or f.reconciliation_type != "aftersales"
            or f.reconciliation_status != "matched" or f.transaction_no != a.alipay_flow_no
            or f.platform_order_no and f.platform_order_no != o.order_no):
        return False
    if a.payment_link_managed:
        if len(links) != 1 or a.status != "auto_linked":
            return False
        link = links[0]
        return (getattr(a, managed_amount_field(link.category), None) == amount
                and a.out_platform_total == amount and link.order_id == o.id and link.after_sales_id == a.id and link.alipay_flow_id == f.id
                and link.status == "confirmed" and link.accounting_target == "aftersales"
                and link.allocation_key == "full" and link.allocated_amount == amount)
    # 人工退货返程与影子账相同。无归属的同笔候选不构成第二笔实付。
    if links:
        link = links[0]
        if not (len(links) == 1 and link.status == "proposed" and link.order_id is None
                and link.after_sales_id is None and link.accounting_target == "aftersales"
                and link.category == "return_service" and link.allocated_amount == amount):
            return False
    return (f.platform_order_no == o.order_no and a.second_inbound_confirmed == "已确认"
            and a.status == "已完成" and o.status in ("closed", "cancelled") and not o.is_refill
            and a.return_pack_freight == amount and amount not in
            (o.actual_freight, o.actual_logistics, o.actual_install, o.actual_packing))


def compare(db, start, end):
    """按售后业务月核销。跨月付款只用于原售后，不能在支付月再次认领。"""
    cases = list(db.scalars(select(Case).where(or_(Case.compensation_fee != 0, Case.good_review_refund != 0,
                                                  Case.second_visit_fee != 0, Case.return_pack_freight != 0,
                                                  Case.payment_link_managed & (Case.direct_compensation != 0)))))
    receipts = _repair_receipts(db, cases)
    repairs = [r for group in receipts.values() for r in group]
    tickets = Counter(r["service_id"] for r in repairs)
    services = {w.id: w for w in db.scalars(select(Service).where(Service.id.in_(list(tickets))))}
    orders = {o.order_no: o for o in db.scalars(select(Order).where(
        Order.order_no.in_({a.platform_order_no for a in cases})))}
    prepay = list(db.scalars(select(PrepayLedger).where(PrepayLedger.category == "aftersales")))
    ledger = {p.pay_no: p for p in prepay if p.pay_no}
    counts = Counter(t for t, in db.execute(select(Case.alipay_flow_no).where(Case.alipay_flow_no.is_not(None))))
    counts.update(r["tx"] for r in repairs)
    txs = {a.alipay_flow_no for a in cases if a.alipay_flow_no} | {r["tx"] for r in repairs}
    flows = defaultdict(list)
    if txs:
        # 退款后缀、同号多次导入和两侧重复引用都需要复核。
        base = func.substr(Flow.transaction_no, 1, func.instr(Flow.transaction_no, "_") - 1) if (
            db.get_bind().dialect.name == "sqlite") else func.split_part(Flow.transaction_no, "_", 1)
        for f in db.scalars(select(Flow).where(or_(Flow.transaction_no.in_(txs), base.in_(txs)))):
            flows[f.transaction_no.partition("_")[0]].append(f)
    occupied = set(db.scalars(select(SupplierBillPayment.flow_id).where(
        SupplierBillPayment.flow_id.in_([f.id for group in flows.values() for f in group]))))
    other = set()
    for model in (PartPurchase, DailyOperation):
        other.update(db.scalars(select(model.alipay_flow_no).where(model.alipay_flow_no.in_(txs))))
    by_case, by_flow = defaultdict(dict), defaultdict(dict)
    for link in db.scalars(select(Link)):
        by_case[link.after_sales_id][link.id] = link
        by_flow[link.alipay_flow_id][link.id] = link

    def included(day):
        return (not start or day and day >= start) and (not end or day and day <= end)

    def empty():
        return dict(expected=Decimal(0), paid=Decimal(0), discount=Decimal(0),
                    refunds=Decimal(0), conflicts=[], refs=[])
    groups = defaultdict(empty)
    used = {}
    for a in cases:
        o, amount, tx = orders.get(a.platform_order_no), _fee(a), a.alipay_flow_no
        repair = receipts[a.id][0] if len(receipts[a.id]) == 1 else None
        if repair:
            tx = repair["tx"]
        key = str(a.processed_at)[:7] if a.processed_at else "(无日期)"
        group = groups[key] if included(a.processed_at) else empty()
        group["expected"] += amount
        fs = flows[tx]
        valid = (not any((v or 0) < 0 for v in (a.compensation_fee, a.good_review_refund,
                 a.second_visit_fee, a.return_pack_freight, a.direct_compensation))
                 and tx and "_" not in tx and counts[tx] == 1 and tx not in other and amount > 0
                 and a.processed_at and not any(f.id in occupied for f in fs))
        links = by_case[a.id].copy()
        for f in fs:
            links.update(by_flow[f.id])
        p = ledger.get(tx)
        if (valid and not repair and not fs and not links and not a.payment_link_managed and p and o
                and p.pay_date and p.order_no == a.platform_order_no and p.amount == amount
                and a.status == "已完成"):
            group["paid"] += amount
            group["refs"].append(f"售后#{a.id} 代付#{p.id}")
            used[tx] = (a, p, group)
            continue
        if valid and not repair and not links and _refund_only(a, o, amount, fs):
            group["expected"] -= amount
            group["refunds"] += amount
            group["refs"].append(f"售后#{a.id} 原单退款")
            used[tx] = (a, None, group)
            continue
        f = fs[0] if valid and len(fs) == 1 and fs[0].transaction_time else None
        if f and (not repair and _direct_ok(a, o, amount, f, list(links.values()))
                  or repair and not links and tickets[repair["service_id"]] == 1
                  and _repair_ok(a, o, amount, repair, services.get(repair["service_id"]), f)):
            group["paid"] -= f.amount
            group["discount"] += amount + f.amount
            group["refs"].append(f"售后#{a.id} 流水#{f.id}")
            used[tx] = (a, f, group)
        else:
            group["conflicts"].append(f"售后#{a.id}付款待核")

    for p in prepay:
        if p.pay_no and p.pay_no in used:
            a, f, group = used[p.pay_no]
            if f is p:
                continue
            if (not f or p.amount != -f.amount or p.order_no and p.order_no != a.platform_order_no
                    or not p.pay_date or p.pay_date != _day(f.transaction_time)):
                group["conflicts"].append(f"代付#{p.id}与原流水冲突")
            continue
        if not included(p.pay_date):
            continue
        key = str(p.pay_date)[:7] if p.pay_date else "(无日期)"
        group = groups[key]
        group["paid"] += p.amount
        group["refs"].append(f"代付#{p.id}")
        # 无法证明归属的台账仍展示，禁止凭同月总额巧合自动关闭。
        group["conflicts"].append(f"代付#{p.id}未找到唯一对应售后")
    return {k: groups[k] for k in sorted(groups)}
