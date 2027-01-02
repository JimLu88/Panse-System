"""Pure evidence indexes for accrual costs and their cash settlements.

A supplier payment is not a second expense. Its batch identity can be proven
before every order/credit allocation is known; keep that allocation open rather
than manufacture an expense in the payment month.
"""
import re
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

from app.services.unified_finance_pricing import money_cents, iso_day


def cents(value):
    try:
        return money_cents(value)
    except (ValueError, TypeError):
        return None


def aggregate_partial_refunds(tables, as_of):
    """Recognize a missing customer refund only from an unambiguous billDetail pair.

    A fee reversal is not a customer refund. Return the original amount and
    event date for the existing order-month formula, without changing cash.
    """
    sales, details = defaultdict(list), defaultdict(list)
    settlements = tables.get("order_settlements", [])
    counts = Counter(r.get("pay_no") for r in settlements)
    for r in settlements:
        if r.get("entry_type") not in {"扣款", "扣款退回"}:
            sales[r.get("order_no")].append(r)
    for r in tables.get("order_details", []):
        details[r.get("order_no")].append(r)
    blocked = set()
    for row in tables.get("after_sales", []):
        blocked.update(re.findall(r"[0-9]{15,22}", str(row.get("platform_order_no") or "")))
    for row in tables.get("alipay_flows", []):
        if (row.get("transaction_type") in ("交易付款", "交易退款", "退款（交易 退款）")
                or row.get("reconciliation_type") in ("refund", "refund_in", "refund_out", "customer_payment")
                or "退款" in str(row.get("remark") or "")):
            for field in ("related_order_no", "platform_order_no", "remark"):
                blocked.update(re.findall(r"[0-9]{15,22}", str(row.get(field) or "")))
    tz = timezone(timedelta(hours=8))
    def stamp(r):
        value = str(r.get("settle_time"))
        if len(value) < 19:
            return None
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
        return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)

    proofs = {}
    for o in tables.get("orders", []):
        oid = o.get("order_no")
        pair = sales.get(oid, [])
        if (len(pair) not in (1, 2) or not re.fullmatch(r"[0-9]{15,22}", oid or "")
                or oid in blocked or o.get("platform") != "淘宝" or o.get("is_refill")
                or o.get("status") not in ("signed", "completed") or o.get("refund_date")
                or o.get("shop_received_amount") is not None
                or any(o.get(k) is not None and cents(o[k]) != 0 for k in
                       ("compensation_fee", "compensation_total", "good_review_refund"))
                or any(d.get("sub_order_no") in blocked for d in details[oid])):
            continue
        if len(pair) == 1:
            # A pre-release item refund may already have reduced the reported
            # payment. Require the original line, separate freight, refund and
            # final credit to agree. No extra refund event or new cash.
            credit = pair[0]
            released = stamp(credit)
            recorded = cents(o.get("refund_amount"))
            freight = cents(o.get("buyer_freight"))
            goods = cents(o.get("buyer_payable_amount"))
            net = cents(o.get("paid_amount"))
            items = [d for d in details[oid] if d.get("amount") is not None or d.get("refund_amount") is not None]
            if (released and len(items) == 1 and items[0].get("source") == "import"
                    and items[0].get("sub_order_no") and items[0].get("line_status") == "signed"
                    and credit.get("source") in ("agent", "wechat") and credit.get("entry_type") == "交易收款"
                    and credit.get("remark") == "订单{" + oid + "}打款"
                    and re.fullmatch(r"[0-9]{15,32}", credit.get("pay_no") or "") and counts[credit["pay_no"]] == 1
                    and iso_day(o.get("order_date")) and iso_day(o["order_date"]) <= released.date().isoformat()
                    == iso_day(o.get("customer_confirmed_date")) <= as_of
                    and cents(credit.get("expense")) == 0 and cents(credit.get("income")) == net
                    and net and net > 0 and freight and freight > 0 and goods and goods > 0
                    and recorded and 0 < recorded < goods and goods + freight == net + recorded
                    and cents(items[0].get("amount")) == goods and cents(items[0].get("refund_amount")) == recorded):
                proofs[oid] = {"already_net": True, "amount_cents": recorded, "receipt_cents": net,
                               "date": released.date().isoformat(), "settlement_ids": [credit["id"]]}
            continue
        if (cents(o.get("refund_amount")) != 0
                or any((d.get("refund_amount") is not None and cents(d["refund_amount"]) != 0)
                       or d.get("refund_status") == "退款成功" for d in details[oid])):
            continue
        if {r.get("entry_type") for r in pair} != {"交易收款", "交易退款(售后)"}:
            continue
        pay, refund = sorted(pair, key=lambda r: r["entry_type"] != "交易收款")
        start, end = stamp(pay), stamp(refund)
        day, gross, amount = iso_day(o.get("order_date")), cents(pay.get("income")), cents(refund.get("expense"))
        if (not day or not start or not end or start > end
                or not day <= start.date().isoformat() <= end.date().isoformat() <= as_of
                or pay.get("source") not in ("wechat", "agent") or pay["source"] != refund.get("source")
                or any(not re.fullmatch(r"[0-9]{15,32}", r.get("pay_no") or "") or counts[r["pay_no"]] != 1
                       for r in pair)
                or pay.get("remark") != "订单{" + oid + "}打款" or refund.get("remark") != "订单{" + oid + "}退款"
                or cents(pay.get("expense")) != 0 or cents(refund.get("income")) != 0
                or gross != cents(o.get("paid_amount")) or not 0 < (amount or 0) < (gross or 0)):
            continue
        proofs[oid] = {"amount_cents": amount, "date": end.date().isoformat(),
                       "settlement_ids": [pay["id"], refund["id"]]}
    return proofs


def confirmed_child_returns(tables, as_of):
    """Join actual payments, child receipts, the original settlement and refund debits.

    One payment ID can cover many children. No estimates, partial matches, duplicate
    postings, unexplained deductions or transfers. Existing order refunds win.
    """
    def stamp(row, field="transaction_time"):
        try:
            d = datetime.fromisoformat(str(row.get(field)))
            tz = timezone(timedelta(hours=8))
            return (d.astimezone(tz) if d.tzinfo else d).replace(tzinfo=None)
        except (ValueError, TypeError):
            return None

    child, owners, paid, returned, settlements = (defaultdict(list) for _ in range(5))
    other, debit_counts, paid_counts = set(), Counter(), Counter()
    for row in tables.get("order_details", []):
        oid, sub = row.get("order_no"), row.get("sub_order_no")
        if sub and sub != oid:
            owners[sub].append(oid)
            child[oid].append(row)
    for row in tables.get("alipay_flows", []):
        if row.get("account") not in ("企业号", "支付宝-企业账号"):
            continue
        tx, kind = row.get("transaction_no"), row.get("transaction_type")
        ref = str(row.get("related_order_no") or "")
        oid = ref[5:] if ref.startswith("T200P") else row.get("platform_order_no")
        note = str(row.get("remark") or "")
        refs = set(re.findall(r"T200P(\d{15,22})(?!\d)", note))
        if kind == "交易付款":
            paid[oid].append(row)
            paid_counts[tx] += 1
        elif kind == "交易退款":
            debit_counts[tx] += 1
            sub = ref.partition("_")[0]
            if (not oid and len(refs) == 1 and owners.get(sub) == list(refs)
                    and row.get("reconciliation_type") in {"refund", "refund_out"}
                    and tx and "售后退款-" + tx + "-T200P" in note):
                returned[next(iter(refs))].append(row)
            else:
                other.update(refs | {oid} | set(owners.get(sub, ())))
        elif "退款" in note or row.get("reconciliation_type") in {"refund", "refund_out"}:
            other.update(refs | {oid})
    for r in tables.get("order_settlements", []):
        settlements[r.get("order_no")].append(r)
    for r in tables.get("after_sales", []):
        other.add(str(r.get("platform_order_no") or "").removeprefix("T200P"))
    proofs = {}
    for order in tables.get("orders", []):
        oid = order.get("order_no")
        if oid not in returned or oid in other or len(paid[oid]) != 1:
            continue
        gross = cents(order.get("paid_amount"))
        original = paid[oid][0]
        tx, start = original.get("transaction_no"), stamp(original)
        if (not gross or gross <= 0 or order.get("is_refill") or not tx or paid_counts[tx] != 1 or not start
                or order.get("status") not in {"signed", "shipped", "completed", "paid"}
                or original.get("reconciliation_type") != "customer_payment"
                or original.get("platform_order_no") not in (None, "", oid)
                or original.get("related_order_no") != "T200P" + oid
                or cents(original.get("amount")) != gross):
            continue
        s = settlements[oid]
        income = [r for r in s if r.get("entry_type") == "交易付款"]
        if (len(income) != 1 or cents(income[0].get("income")) != gross
                or stamp(income[0], "settle_time") != start
                or cents(income[0].get("expense")) != 0
                or len({r.get("pay_no") for r in s}) != len(s)
                or any(r.get("entry_type") not in {"交易付款", "交易分账", "分账"}
                       or "退款" in str(r.get("remark") or "") + str(r.get("description") or "")
                       or not r.get("pay_no") or r.get("pay_no") == tx
                       for r in s)):
            continue
        amounts = {r["sub_order_no"]: cents(r.get("amount")) for r in child[oid]}
        rows = returned[oid]
        if (len(rows) < 2 or len(amounts) != len(rows) or debit_counts[tx] != len(rows)
                or len(child[oid]) != len(rows)
                or any(r.get("source") != "import" for r in child[oid])
                or any(not n or n <= 0 for n in amounts.values()) or sum(amounts.values()) != gross
                or len({r.get("id") for r in rows}) != len(rows)
                or len({stamp(r) for r in rows}) != len(rows)
                or len({cents(r.get("balance")) for r in rows}) != len(rows)):
            continue
        if any(not r.get("id") or r.get("transaction_no") != tx or not stamp(r) or stamp(r) < start
               or stamp(r).date().isoformat() > as_of or cents(r.get("balance")) is None
               or (cents(r.get("amount")) or 0) >= 0 for r in rows):
            continue
        if {r["related_order_no"].partition("_")[0]: -cents(r["amount"]) for r in rows} != amounts:
            continue
        if cents(order.get("refund_amount")) not in (0, gross):
            continue
        proofs[oid] = {"amount_cents": gross, "date": max(stamp(r) for r in rows).date().isoformat(),
                       "receipt_id": original["id"], "flow_ids": sorted(r["id"] for r in rows),
                       "child_ids": sorted(amounts)}
    return proofs


def margin_order_id(flow):
    """Only original, specifically referenced Alipay guarantee disbursements."""
    if (flow.get("transaction_type") != "其它"
            or flow.get("reconciliation_type") not in {"refund", "refund_out"}
            or not str(flow.get("transaction_no") or "").strip()):
        return None
    match = re.fullmatch(r"T200P(\d+)", str(flow.get("related_order_no") or ""))
    if not match:
        return None
    oid = match[1]
    pno = str(flow.get("platform_order_no") or "")
    note = str(flow.get("remark") or "")
    if (pno and pno != oid) or "保证金退款-" not in note:
        return None
    if set(re.findall(r"T200P(\d+)", note)) != {oid}:
        return None
    if any(w in note for w in ("消费券", "划转", "过户", "内部转账")):
        return None
    return oid


def split_margin_proof(tables, order, candidates, as_of):
    """Verify a partial legacy refund against separate guarantee debits for all children.

    The first debit was copied into both the order and its automatic aftersales row.
    Only the independently evidenced remainder goes into the Feishu margin column.
    """
    oid = str(order.get("order_no") or "")
    gross, stored = cents(order.get("paid_amount")), cents(order.get("refund_amount"))
    if (not gross or not stored or not 0 < stored <= gross or order.get("is_refill")
            or order.get("platform") != "淘宝" or order.get("status") not in {"signed", "completed"}
            or not order.get("ship_date") or not re.fullmatch(r"\d{15,22}", oid)):
        return
    debits = [r for r in candidates if margin_order_id(r) == oid and r.get("account") == "企业号"]
    if len(debits) != 2:
        return
    tx = str(debits[0]["transaction_no"])
    ref = "T200P" + oid
    flows = [r for r in tables.get("alipay_flows", []) if r.get("account") in ("企业号", "支付宝-企业账号")
             and (r.get("transaction_no") == tx or r.get("related_order_no") == ref
                  or r.get("platform_order_no") == oid or ref in str(r.get("remark") or ""))]
    paid = [r for r in flows if r.get("transaction_type") == "交易付款"]
    if (len(paid) != 1 or paid[0].get("transaction_no") != tx or paid[0].get("related_order_no") != ref
            or paid[0].get("platform_order_no") not in (None, "", oid)
            or paid[0].get("reconciliation_type") != "customer_payment" or cents(paid[0].get("amount")) != gross
            or any(r not in debits + paid and (r.get("reconciliation_type") != "platform_fee"
                   or "退款" in str(r.get("remark") or "") or r.get("transaction_type") == "交易退款")
                   for r in flows)):
        return
    amounts = [cents(r.get("amount")) for r in debits]
    if (any(not a or a >= 0 for a in amounts) or sum(amounts) != -gross or len(set(amounts)) != 2
            or len({r.get("id") for r in debits if r.get("id")}) != 2
            or any(r.get("transaction_no") != tx or r.get("platform_order_no") != oid
                   or not str(r.get("remark")).endswith("保证金退款-" + tx + "-" + ref) for r in debits)):
        return
    def local_stamp(value):
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo:
            stamp = stamp.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return stamp
    statements = [r for r in tables.get("order_settlements", []) if r.get("order_no") == oid]
    income = [r for r in statements if r.get("entry_type") == "交易付款"]
    if (len(income) != 1 or cents(income[0].get("income")) != gross or cents(income[0].get("expense")) != 0
            or len({r.get("pay_no") for r in statements if r.get("pay_no")}) != len(statements)
            or any(r.get("entry_type") not in ("交易付款", "交易分账", "分账")
                   or "退款" in str(r.get("description")) + str(r.get("remark")) for r in statements)):
        return
    try:
        start = local_stamp(paid[0].get("transaction_time"))
        ordered = sorted(debits, key=lambda r: local_stamp(r.get("transaction_time")))
        first, last = [local_stamp(r.get("transaction_time")) for r in ordered]
        if (local_stamp(income[0].get("settle_time")) != start or not start < first < last
                or first.date() != last.date() or last.date().isoformat() > as_of
                or local_stamp(order["ship_date"]).date() > first.date()
                or (order.get("refund_date") and local_stamp(order["refund_date"]).date() != first.date())):
            return
    except (ValueError, TypeError, OverflowError):
        return
    children = [r for r in tables.get("order_details", []) if r.get("order_no") == oid
                and r.get("sub_order_no") and r["sub_order_no"] != oid]
    child_ids = {r["sub_order_no"] for r in children}
    if (len(children) != 2 or len(child_ids) != 2
            or any(r.get("order_no") != oid and r.get("sub_order_no") in child_ids
                   for r in tables.get("order_details", []))
            or any(str(r.get("related_order_no") or "").partition("_")[0] in child_ids
                   and (r.get("transaction_type") == "交易退款" or r.get("reconciliation_type") in ("refund","refund_out"))
                   for r in tables.get("alipay_flows", []))
            or any(r.get("source") != "import" or r.get("line_status") != "signed"
                   or cents(r.get("amount")) not in [-a for a in amounts]
                   or (r.get("refund_amount") is not None and cents(r["refund_amount"]) != 0) for r in children)
            or sum(cents(r["amount"]) for r in children) != gross):
        return
    mirrors = [r for r in tables.get("after_sales", []) if r.get("platform_order_no") in (oid, ref)
               or r.get("alipay_flow_no") == tx]
    if len(mirrors) != 1:
        return
    mirror = mirrors[0]
    saved = -cents(ordered[0]["amount"])
    if (stored not in (saved, gross) or mirror.get("status") != "auto" or mirror.get("payment_link_managed")
            or mirror.get("platform_order_no") != oid or mirror.get("alipay_flow_no") != tx
            or cents(mirror.get("out_platform_total")) != saved or cents(mirror.get("direct_compensation")) != 0
            or mirror.get("reason") != ordered[0].get("remark") or mirror.get("second_inbound_confirmed")
            or any(r.get("after_sales_id") == mirror.get("id") or r.get("alipay_flow_id") in {d["id"] for d in debits}
                   for r in tables.get("after_sales_payment_links", []))):
        return
    return {"amount_cents": gross, "date": last.date().isoformat(), "flow_ids": [r["id"] for r in ordered],
            "receipt_id": paid[0]["id"], "child_ids": sorted(r["sub_order_no"] for r in children),
            "stored_cents": stored, "transaction_no": tx}


def margin_mirrors(refunds, aftersales):
    """Match each separate debit only once, including shared transaction IDs."""
    from collections import Counter
    remaining = Counter((tx, value) for tx, value in refunds)
    mirrors = set()
    for row in sorted(aftersales, key=lambda r: str(r.get("id"))):
        if (row.get("id") is None or row.get("payment_link_managed")
                or "保证金退款-" not in str(row.get("reason") or "")):
            continue
        pair = (str(row.get("alipay_flow_no") or ""), cents(row.get("direct_compensation")))
        if remaining[pair] > 0:
            remaining[pair] -= 1
            mirrors.add(row["id"])
    return mirrors


def _automatic_spend_mirrors(tables):
    """Index generated references only. Any competing use of the cash vetoes the match."""
    refs = defaultdict(list)
    for table, rows in tables.items():
        if table == "alipay_flows" or not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("alipay_flow_no"):
                refs[str(row["alipay_flow_no"])].append((table, row))
    linked = {r.get("purchase_id") for t in ("purchase_cost_sources", "purchase_cost_links")
              for r in tables.get(t, [])}
    linked.update(r.get("part_purchase_id") for t in ("order_accessory_items", "procurement_inquiries")
                  for r in tables.get(t, []))
    returned = {r.get("related_purchase_no") for r in tables.get("part_returns", [])}
    mirrors = {}
    for number, hits in refs.items():
        if len(hits) != 1:
            continue
        table, row = hits[0]
        if not row.get("id") or row.get("related_order_no") or row.get("source_file_id"):
            continue
        if table == "daily_operations":
            if (row.get("payment_account") != "支付宝-主力号" or row.get("payment_method") != "支付宝"
                    or row.get("expense_type") != "生活服务" or row.get("category") != "服务费"
                    or not re.fullmatch(r"P20[0-9]{20,}", str(row.get("item") or ""))):
                continue
            party = row.get("recipient")
        elif table == "part_purchases":
            if (row.get("purchase_type") != "存疑(系统按流水自动归类)" or row.get("material_code")
                    or row.get("tracking_no") or row.get("payment_method") != "支付宝"
                    or not row.get("purchase_no") or row["purchase_no"] in returned
                    or row["id"] in linked or cents(row.get("total_amount")) != cents(row.get("amount"))):
                continue
            party = row.get("supplier")
        else:
            continue
        mirrors[number] = (f"{table}:{row['id']}", party, cents(row.get("amount")))
    return mirrors, refs


def fully_refunded_pending_purchases(tables, cash_events):
    """Exact composite refund IDs can clear a fully returned provisional spend.

    No names, nearby amounts, partial credits or existing order costs qualify.
    All raw candidates must be unique and agree with the captured cash facts.
    """
    flows=tables.get('alipay_flows', [])
    events={e['source_id']:e for e in cash_events}
    by_number=defaultdict(list)
    mirrors, references = _automatic_spend_mirrors(tables)
    refunds_by_original=defaultdict(list)
    for row in flows:
        number=str(row.get('transaction_no') or '')
        by_number[number].append(row)
        if '_' in number and f'alipay_flows:{row.get("id")}' in events:
            refunds_by_original[number.split('_',1)[0]].append(row)
    result={}
    sales_orders={str(r.get('order_no') or '') for r in tables.get('orders',[])}
    def stamp(value):
        parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return parsed.replace(tzinfo=timezone(timedelta(hours=8))) if parsed.tzinfo is None else parsed
    occupied = {r.get("alipay_flow_id") for r in tables.get("after_sales_payment_links", [])}
    occupied.update(r.get("flow_id") for r in tables.get("supplier_bill_payments", []))
    for original in flows:
        number=str(original.get('transaction_no') or '')
        platform=str(original.get('platform_order_no') or '')
        event=events.get(f'alipay_flows:{original.get("id")}')
        legacy=(event is not None and event.get('account_id')=='account:佳宝号'
                and original.get('reconciliation_type') in ('personal','other')
                and re.fullmatch(r'\d{12,30}',platform) is not None
                and platform not in sales_orders
                and original.get('related_order_no')=='T200P'+platform)
        standard=(event is not None and event.get('account_id')=='account:主力号'
                  and original.get('reconciliation_type') in ('pending_review','other'))
        # A negative customer-payment label alone is never a refund. Require its
        # unique generated mirror AND the composite return number on the same account.
        mirror = mirrors.get(number)
        related = str(original.get("related_order_no") or "")
        automatic = bool(mirror and event and event.get("account_id") == "account:主力号"
                         and original.get("reconciliation_type") == "customer_payment"
                         and original.get("transaction_type") == ("生活服务" if mirror[0].startswith("daily_operations:") else "家居家装")
                         and not platform and original.get("id") not in occupied
                         and original.get("reconciliation_status") in (None, "open")
                         and related not in sales_orders
                         and related.removeprefix("T200P") not in sales_orders
                         and mirror[1] == original.get("counterparty") and mirror[2] == -event["amount_cents"]
                         and re.fullmatch(r"[0-9]{28}", number))
        if (not event or event['amount_cents']>=0 or not (standard or legacy or automatic)
                or not re.fullmatch(r'\d{12,40}',number) or len(by_number[number])!=1
                or not original.get('related_order_no') or not original.get('counterparty')):
            continue
        candidates=refunds_by_original[number]
        if not candidates:continue
        if automatic:
            if len(candidates) != 1:
                continue
            credit_row = candidates[0]
            credit_no = credit_row["transaction_no"]
            if (credit_no in references or credit_row.get("transaction_type") != "退款"
                    or credit_row.get("id") in occupied
                    or credit_row.get("reconciliation_status") not in (None, "open")
                    or credit_row.get("platform_order_no")
                    or not re.fullmatch(r"R?[0-9]{15,50}", credit_no[len(number)+1:])):
                continue
        refunds=[]
        for refund in candidates:
            credit=events[f'alipay_flows:{refund["id"]}']
            try:
                valid=(len(by_number[str(refund['transaction_no'])])==1
                    and (refund.get('reconciliation_type')=='refund_in' if not legacy else
                         refund.get('reconciliation_type')=='customer_payment'
                         and refund.get('transaction_type')=='退款'
                         and str(refund.get('platform_order_no') or '')==platform
                         and str(refund['transaction_no']).split('_')[1]==platform)
                    and str(refund.get('remark') or '').startswith('退款-')
                    and refund.get('related_order_no')==original['related_order_no']
                    and refund.get('counterparty')==original['counterparty']
                    and credit['account_id']==event['account_id'] and credit['amount_cents']>0
                    and cents(refund.get('amount'))==credit['amount_cents']
                    and stamp(refund.get('transaction_time'))>=stamp(original.get('transaction_time')))
            except (ValueError,TypeError):valid=False
            if not valid:break
            refunds.append(credit)
        if len(refunds)!=len(candidates) or sum(r['amount_cents'] for r in refunds)!=-event['amount_cents']:
            continue
        if cents(original.get('amount'))!=event['amount_cents']:continue
        result[event['id']]={'source':'exact_full_refund_of_pending_purchase',
            'payment_source_id':event['source_id'],'payment_cash_event_id':event['id'],
            'original_amount_cents':-event['amount_cents'],
            'refund_amounts_cents':[r['amount_cents'] for r in refunds],
            'refund_cash_event_ids':[r['id'] for r in refunds],
            'refund_source_ids':[r['source_id'] for r in refunds],
            'original_transaction_no':number,'net_cost_cents':0,
            'formula':'原付款金额 - SUM(同原交易已到账退款) = 0'}
        if automatic:
            result[event["id"]]["automatic_spend_mirror"] = mirror[0]
        if legacy:
            result[event['id']].update(legacy_purchase_refund=True,
                original_category=original['reconciliation_type'],
                correction='原分类客户付款实际为同一购买交易的全额退款；不新增销售收入')
    return result


def refund_covered_aftersales(tables, cash_events):
    """Only exact platform refund identities balanced to the saved order refund.

    A supplier repair/material payment is never assumed to be a customer refund.
    """
    events = {e['source_id']: e for e in cash_events}
    groups = defaultdict(list)
    for row in tables.get('alipay_flows', []):
        event = events.get(f'alipay_flows:{row["id"]}')
        if not event or event['amount_cents'] >= 0 or event.get('account_id') != 'account:企业号':
            continue
        recon = row.get('reconciliation_type')
        remark = str(row.get('remark') or '')
        identities = set(re.findall(r'T200P(\d{12,30})(?!\d)', remark))
        if recon == 'aftersales' and '售后支付-' in remark and len(identities) == 1:
            oid = next(iter(identities))
            if row.get('platform_order_no') not in (None, '', oid):
                continue
            groups[oid].append((event, True))
        elif recon == 'refund' and row.get('platform_order_no'):
            groups[str(row['platform_order_no'])].append((event, False))
    result = set()
    for order in tables.get('orders', []):
        rows = groups.get(str(order.get('order_no')), [])
        amount = cents(order.get('refund_amount'))
        if rows and amount is not None and amount > 0 and amount == -sum(e['amount_cents'] for e, _ in rows):
            result.update(e['id'] for e, is_aftersales in rows if is_aftersales)
    return result


def _installation_identity(row, order):
    return hashlib.sha256(json.dumps({'bill': row, 'order': order}, sort_keys=True,
        ensure_ascii=False, separators=(',', ':'), default=str).encode()).hexdigest()


def snapshot_installation_reviews(db, tables):
    """Capture only conclusions in the same source transaction; keep contact data private."""
    from sqlalchemy import select
    from app.models.order import Order
    from app.models.finance import WanshifuOrder
    from app.services.wanshifu_order_service import review_match
    raw_orders = {str(r.get('order_no')): r for r in tables.get('orders', [])}
    raw_bills = {str(r['id']): r for r in tables.get('wanshifu_orders', [])}
    bills = db.execute(select(WanshifuOrder).where(WanshifuOrder.id.in_([int(k) for k in raw_bills]))).scalars().all()
    orders = {o.order_no: o for o in db.execute(select(Order).where(
        Order.order_no.in_({w.matched_order_no for w in bills if w.matched_order_no}))).scalars().all()}
    return {str(w.id): {'source_sha256': _installation_identity(raw_bills[str(w.id)], raw_orders.get(w.matched_order_no)),
        'review': review_match(w, orders.get(w.matched_order_no))} for w in bills}


def installation_match_reviews(tables, evidence=None):
    """Replay the shared match review against frozen rows, without a DB session."""
    from app.services.wanshifu_order_service import review_match

    def timestamp(value):
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value)) if value else None
        except ValueError:
            return None

    raw_orders = {str(r.get('order_no')): r for r in tables.get('orders', [])}
    orders = {}
    for row in tables.get('orders', []):
        order = SimpleNamespace(**{key: row.get(key) for key in (
            'order_no', 'status', 'product_name', 'sku', 'customer_name',
            'customer_phone', 'customer_address', 'tracking_no')})
        day = timestamp(row.get('order_date'))
        order.order_date = day.date() if day else None
        orders[str(row.get('order_no'))] = order
    reviews = {}
    for row in tables.get('wanshifu_orders', []):
        if evidence is not None:
            raw_order = raw_orders.get(str(row.get('matched_order_no')))
            proof = evidence.get(str(row['id']), {})
            if proof.get('source_sha256') == _installation_identity(row, raw_order):
                reviews[str(row['id'])] = proof['review']
            else:
                reviews[str(row['id'])] = {'state': 'pending_review', 'allow_cost_write': False,
                    'reasons': ['安装匹配核验证据与本批原记录不一致']}
            continue
        if row.get('match_method') in {'phone_full', 'phone_base', 'track', 'name_city', 'name_unique'} and 'customer_phone' not in row:
            reviews[str(row['id'])] = {'state': 'legacy_snapshot_unreviewed', 'allow_cost_write': True,
                'reasons': ['旧快照未保存匹配核验结果，保留原口径，未视为重新核验通过']}
            continue
        record = SimpleNamespace(**{key: row.get(key) for key in (
            'status', 'match_method', 'matched_order_no', 'match_note', 'address',
            'province', 'city', 'district', 'customer_name', 'customer_phone', 'tracking_no')})
        record.created_time = timestamp(row.get('created_time'))
        record.finished_time = timestamp(row.get('finished_time'))
        reviews[str(row['id'])] = review_match(record, orders.get(str(record.matched_order_no)))
    return reviews


def service_review(tables, cutoff, guards):
    """One case per original bill line. Never choose a new order or change cash."""
    orders = defaultdict(list)
    for order in tables.get('orders', []):
        if order.get('order_no'):
            orders[str(order['order_no'])].append(order)
    for table, key, money, fee, date_key in (
        ('packing_bills','matched_order_no','packing_fee','packing','row_date'),
        ('logistics_bills','order_no','freight_amount','logistics','bill_date'),
    ):
        for r in tables.get(table, []):
            if r.get('excluded') or (table=='logistics_bills' and r.get('row_type') not in (None,'','line','detail')):
                continue
            observed = iso_day(r.get(date_key))
            if observed and observed > cutoff:
                continue
            oid = str(r.get(key) or '')
            hits = orders.get(oid, [])
            reasons = []
            candidate = ''
            if not oid or len(hits)!=1:
                reasons.append('缺匹配单号' if not oid else '主单缺失或重复')
                raw = str(r.get('order_no') or '')
                if table=='packing_bills' and len(orders.get(raw, []))==1:
                    candidate = raw
            else:
                order = hits[0]
                start = iso_day(order.get('order_date'))
                if observed and start and observed < start:
                    reasons.append('早于下单')
                if str(order.get('status') or '').casefold() in guards['取消状态']:
                    reasons.append('已取消')
                if any(term in str(order.get('product_name') or '') for term in guards['木样识别']):
                    reasons.append('木样')
                if not start or not observed:
                    reasons.append('日期不完整')
            if cents(r.get(money)) is None:
                reasons.append('金额缺失')
            if reasons:
                yield dict(source=table+':'+str(r['id']), oid=oid, fee=fee, day=observed,
                           reasons=reasons, candidate=candidate, amount=cents(r.get(money)))


def _installation_service(row):
    # Old installation snapshots did not always carry the service type.
    # Explicit maintenance/repair is independently checked against after-sales.
    service = str(row.get('service_type') or '').strip()
    return not service or ('安装' in service and not any(s in service for s in ('维修', '返修', '保养', '更换配件')))


def service_bills(tables, cutoff, *, installation_reviews=None):
    """Only original detail with an exact order identity; totals never qualify."""
    result = defaultdict(list)
    if installation_reviews is None:
        installation_reviews = installation_match_reviews(tables)
    uncertain_orders = {str(r.get('matched_order_no')) for r in tables.get('wanshifu_orders', [])
        if _installation_service(r) and installation_reviews[str(r['id'])]['state'] == 'pending_review'}
    for table, field, amount, category, day in (
        ('packing_bills', 'matched_order_no', 'packing_fee', 'packing', 'row_date'),
        ('logistics_bills', 'order_no', 'freight_amount', 'logistics', 'bill_date'),
        ('wanshifu_orders', 'matched_order_no', 'net_amount', 'install', 'finished_time'),
    ):
        for row in tables.get(table, []):
            oid = str(row.get(field) or '')
            value = cents(row.get(amount))
            observed = iso_day(row.get(day))
            if not oid or value is None or value < 0 or row.get('excluded'):
                continue
            if observed and observed > cutoff:
                continue
            if table == 'logistics_bills' and row.get('row_type') not in (None, '', 'detail', 'line'):
                continue
            if table == 'wanshifu_orders' and (not _installation_service(row) or row.get('status') not in ('交易成功', '已完成')):
                continue
            if table == 'wanshifu_orders' and not installation_reviews[str(row['id'])]['allow_cost_write']:
                continue
            if table == 'wanshifu_orders' and oid in uncertain_orders:
                continue  # A valid subset cannot prove the whole saved installation amount.
            # A zero placeholder is not proof that a service was free.
            if value == 0:
                continue
            result[(oid, category)].append((value, f'{table}:{row["id"]}'))
    return result


def verified_service_actual(index, oid, category, actual):
    rows = index.get((oid, category), [])
    if actual is None or not rows or sum(v for v, _ in rows) != actual:
        return None
    return {'source': 'matched_original_service_bills',
            'source_ids': [key for _, key in rows], 'coverage': 'stored_order_actual_equals_all_matched_bills'}


def _installation_original(packet, proof, bill, order):
    """Read the two original service operands. Missing concessions are never inferred."""
    paid = proof['amount_cents']
    if 'service_original' not in proof:
        return paid, None
    row = proof['service_original']
    if not isinstance(row, dict):
        return None, None
    sha = row.get('document_sha256')
    doc = packet.get('documents', {}).get(sha) or {}
    gross, discount = row.get('gross_cents'), row.get('random_discount_cents')
    if (not isinstance(sha, str) or not re.fullmatch('[a-f0-9]{64}', sha)
            or doc.get('verified_original') is not True or doc.get('kind') != 'wanshifu_annual'
            or sha == proof['document_sha256'] or type(row.get('line')) is not int or row['line'] < 1
            or not row.get('service_no') or row['service_no'] != bill.get('wsf_order_no')
            or bill.get('service_type') != '家具|安装' or row.get('primary_only') is not True
            or cents(order.get('refund_amount')) != 0
            or any(type(v) is not int for v in (gross, discount, paid, row.get('cash_cents')))
            or discount < 0 or paid <= 0 or gross != paid + discount or row['cash_cents'] != paid
            or cents(bill.get('service_fee')) != gross):
        return None, None
    return gross, row


def _transferred_installation(n, proof, parent, service_order, component, gross):
    """Only recognize an existing, mutually documented cost. Never move the service order."""
    child = proof['service_order_no']
    oid = parent['order_no']
    pair = {child, oid}
    if (not all(re.fullmatch(r'[0-9]{12,30}', k) for k in pair) or len(pair) != 2
            or service_order.get('id') != proof.get('service_order_id')
            or any(o.get('qty') != 1 or o.get('status') != 'signed' or o.get('is_refill')
                   or o.get('is_custom') or cents(o.get('refund_amount')) != 0
                   or not iso_day(o.get('order_date')) or not iso_day(o.get('ship_date'))
                   or not iso_day(o['order_date']) <= iso_day(o['ship_date']) <= n.as_of
                   for o in (parent, service_order))
            or parent['ship_date'] != service_order['ship_date']
            or not parent.get('product_name') or parent['product_name'] != service_order.get('product_name')
            or cents(service_order.get('actual_install')) != 0 or cents(service_order.get('install_fee')) != 0
            or cents(parent.get('install_fee')) != gross or component.get('actuals')
            or component.get('conservative_cents') != gross or n.install_review_by_order.get(oid)
            or (child, 'install') in n.service_holds):
        return None
    # Explicit source and destination statements, not a customer/amount match.
    if (not re.fullmatch(r'用户确认补差价无独立成本，成本归主订单\s*' + oid + r'(?:；平台扣点及税费不变)?',
                         str(service_order.get('remark') or '').strip())
            or not (note := re.fullmatch(child + r'补差价单费用归入：打包(\d+(?:\.\d{1,2})?)、物流(\d+(?:\.\d{1,2})?)、安装(\d+(?:\.\d{1,2})?)元',
                                         str(parent.get('remark') or '').strip()))
            or [cents(v) for v in note.groups()] != [cents(parent.get('actual_packing')),
                                                     cents(parent.get('actual_logistics')), gross]):
        return None
    transfers = [r for r in n.n['manual_decisions'] if r.get('order_id') == child
                 and r.get('decision') == 'confirmed_cost_on_primary_order']
    tables = n.tables
    if (len(transfers) != 1 or transfers[0].get('primary_order_id') != oid
            or any(r.get('order_id') == child and r.get('category') == 'install' for r in n.n['components'])
            or any(r.get('platform_order_no') in pair for r in tables.get('after_sales', []))
            or any(r.get('order_id') in (parent['id'], service_order['id'])
                   for r in tables.get('after_sales_payment_links', []))):
        return None
    records = [r for r in tables.get('factory_orders', [])
               if r.get('platform_order_no') in pair or r.get('related_primary_order_no') in pair]
    by_no = {r.get('platform_order_no'): r for r in records}
    items = [r for r in tables.get('factory_recon_items', [])
             if pair.intersection(r.get(k) for k in ('order_no', 'extra_order_no1', 'extra_order_no2'))]
    if len(records) != 2 or by_no.keys() != pair or len(items) != 1:
        return None
    base, addon, item = by_no[oid], by_no[child], items[0]
    if (any(r.get('voided_at') or r.get('payment_status') != 'paid' for r in records)
            or base.get('factory_cost_type') != 'normal' or base.get('source_order_id') != parent['id']
            or not base.get('settlement_payment_id') or base['settlement_payment_id'] != addon.get('settlement_payment_id')
            or addon.get('source_order_id') != service_order['id'] or addon.get('factory_cost_type') != 'same_order_topup'
            or addon.get('related_primary_order_no') != oid or cents(addon.get('factory_bill_amount')) != 0
            or item.get('order_no') != oid or item.get('extra_order_no1') != child or item.get('extra_order_no2')
            or item.get('qty') != 1 or item.get('id') != proof.get('factory_item_id')
            or not re.fullmatch('[0-9a-f]{64}', str(item.get('source_file_hash') or ''))
            or item['source_file_hash'] != proof.get('factory_sha256')
            or (cents(item.get('settle_price')) or 0) <= 0
            or cents(item['settle_price']) != cents(base.get('factory_bill_amount'))
            or cents(item['settle_price']) != cents(parent.get('actual_cost'))):
        return None
    return {'id': component['id'] + ':actual', 'start': 0, 'quantity': 1, 'final': True,
            'amount_cents': gross, 'evidence': {'source': 'matched_original_service_bills',
            'source_ids': [f"wanshifu_orders:{proof['service_id']}"], 'service_order_no': child,
            'factory_item_id': item['id'], 'coverage': 'confirmed_cost_on_primary_order'}}


def _first_install_before_repair(n, bills, proof):
    """Only separate an independently numbered later repair for this receipt.

    Keep both original rows and all repair review flags in the source index.
    The caller still validates the annual bill, mobile receipt and order cost.
    """
    if (len(bills) != 2 or not isinstance(proof.get('service_original'), dict)
            or 'service_order_no' in proof):
        return bills
    primary = [pair for pair in bills if pair[0].get('id') == proof['service_id']]
    if len(primary) != 1:
        return bills
    bill = primary[0][0]
    repair = next(row for row, _ in bills if row is not bill)
    no = repair.get('wsf_order_no')
    fee = cents(repair.get('net_amount'))
    if (bill.get('service_type') != '家具|安装' or repair.get('service_type') != '家具|维修'
            or repair.get('status') != '交易成功' or repair.get('excluded')
            or not isinstance(no, str) or not no.strip() or no != no.strip()
            or no == bill.get('wsf_order_no')
            or sum(r.get('wsf_order_no') == no for r in n.tables['wanshifu_orders']) != 1
            or not fee or fee < 0 or fee != cents(repair.get('service_fee'))
            or fee in (proof['amount_cents'], cents(bill.get('net_amount')))):
        return bills
    local = timezone(timedelta(hours=8))

    def stamp(value):
        dt = datetime.fromisoformat(str(value))
        return dt.replace(tzinfo=local) if dt.tzinfo is None else dt.astimezone(local)

    try:
        start, end, followup, finish = (stamp(row.get(key)) for row in (bill, repair)
                                        for key in ('created_time', 'finished_time'))
    except (ValueError, OverflowError):
        return bills
    if not (start <= end < followup <= finish and finish.date().isoformat() <= n.as_of):
        return bills
    return primary


def clear_phone_installations(n):
    """Apply signed, previously reviewed mobile receipts against one final service component.

    Never promote a legacy automatic match, create a service cost or infer a
    vendor from the amount. Original references stay on the payment evidence.
    """
    from app.services.unified_finance_hash import canonical_digest
    packet = n.source.get('cash_direction_evidence') or {}
    receipts = packet.get('installation_receipts', [])
    if not receipts:
        return
    if packet.get('installation_digest') != canonical_digest(receipts):
        raise ValueError('installation_receipt_digest')
    for field in ('flow_id', 'service_id', 'order_id', 'transaction_no', 'source_line'):
        if len({p[field] for p in receipts}) != len(receipts):
            raise ValueError('installation_receipt_duplicate')
    originals = [p['service_original'] for p in receipts if isinstance(p.get('service_original'), dict)]
    for refs in ([(v.get('document_sha256'), v.get('line')) for v in originals],
                 [v.get('service_no') for v in originals]):
        if len(refs) != len(set(refs)):
            raise ValueError('installation_receipt_duplicate')
    t = n.tables
    for proof in receipts:
        tx = proof['transaction_no']
        oid = proof['order_no']
        eid = 'alipay:' + str(proof['flow_id'])
        event = n.cash_by_id.get(eid)
        amount = proof['amount_cents']
        service_oid = proof.get('service_order_no', oid)
        if not isinstance(service_oid, str) or not service_oid:
            continue
        sources = [r for r in t.get('alipay_flows', []) if r.get('transaction_no') == tx or
                   str(r.get('transaction_no') or '').startswith(tx + '_') or
                   (r.get('platform_order_no') in (oid, service_oid) and r.get('reconciliation_type') == 'install')]
        bills = n.install_review_by_order.get(service_oid, [])
        bills = _first_install_before_repair(n, bills, proof)
        costs = [r for r in n.n['components'] if r.get('order_id') == oid and r['category'] == 'install']
        orders = [r for r in t.get('orders', []) if r.get('order_no') == oid]
        overlaps = [r for r in n.n['period_expense_candidates'] if r.get('cash_event_id') == eid]
        daily = [r for r in t.get('daily_operations', []) if r.get('alipay_flow_no') == tx]
        doc = packet.get('documents', {}).get(proof['document_sha256']) or {}
        if not event or any(len(rows) != 1 for rows in (sources, bills, costs, orders, overlaps)) or len(daily) > 1:
            continue
        flow, component, order, candidate = sources[0], costs[0], orders[0], overlaps[0]
        bill, review = bills[0]
        gross, original = _installation_original(packet, proof, bill, order)
        if (gross is None or review.get('state') not in ('verified_auto', 'explicit_reference') or not review.get('allow_cost_write')
                or bill['id'] != proof['service_id'] or bill.get('status') != '交易成功'
                or cents(bill.get('net_amount')) != gross or not _installation_service(bill)
                or not iso_day(bill.get('finished_time')) or iso_day(bill['finished_time']) > n.as_of
                or order['id'] != proof['order_id'] or order.get('status') != 'signed'
                or order.get('is_refill') or cents(order.get('actual_install')) != gross
                or (oid, 'install') in n.service_holds):
            continue
        if service_oid != oid:
            children = [r for r in t['orders'] if r.get('order_no') == service_oid]
            ship = iso_day(children[0].get('ship_date')) if len(children) == 1 else None
            created = iso_day(bill.get('created_time'))
            if not original or not ship or not created or not ship <= created <= iso_day(bill['finished_time']):
                continue
            actual = _transferred_installation(n, proof, order, children[0], component, gross)
            if not actual:
                continue
        elif len(component.get('actuals', [])) == 1:
            actual = component['actuals'][0]
        else:
            continue
        basis = actual.get('evidence') or {}
        if (basis.get('source') != 'matched_original_service_bills'
                or basis.get('source_ids') != [f"wanshifu_orders:{bill['id']}"]
                or not actual.get('final') or actual.get('amount_cents') != gross
                or type(amount) is not int or amount <= 0
                or event['amount_cents'] != -amount or event.get('transfer_id')
                or event['account_id'] != 'account:主力号' or flow['id'] != proof['flow_id']
                or not re.fullmatch(r'[0-9]{20,40}', tx) or flow.get('transaction_no') != tx
                or not proof['merchant_no'] or flow.get('related_order_no') != proof['merchant_no']
                or flow.get('platform_order_no') != oid or flow.get('reconciliation_status') != 'matched'
                or flow.get('reconciliation_type') != 'install' or proof['state'] != '交易成功'
                or proof['direction'] != '支出' or doc.get('verified_original') is not True
                or not re.fullmatch('[a-f0-9]{64}', proof['document_sha256'])
                or not re.fullmatch('[a-f0-9]{64}', proof['settlement_sha256'])
                or type(proof['source_line']) is not int or proof['source_line'] < 1
                or candidate.get('category') != '安装' or candidate.get('deduplication_confirmed') is not False
                or candidate.get('treatment') != 'existing_cost_reserve_pending_allocation'
                or candidate.get('amount_cents') != amount or 'payment:' + eid in n.payment_ids
                or eid in n.budget_cash_ids or any(r.get('component_id') == component['id'] for r in n.n['allocations'])
                or any(r.get('alipay_flow_id') == flow['id'] for r in t.get('after_sales_payment_links', []))
                or any(r.get('flow_id') == flow['id'] for r in t.get('supplier_bill_payments', []))
                or any(r.get('alipay_flow_no') == tx for k in ('part_purchases','after_sales','refill_records',
                       'factory_settlement_payments','outsourcing_expenses') for r in t.get(k, []))):
            continue
        if daily:
            if (candidate['source_id'] != f"daily_operations:{daily[0]['id']}"
                    or cents(daily[0].get('amount')) != amount):
                continue
        elif candidate['source_id'] != event['source_id']:
            continue
        if original:
            if (component['quantity'] != 1 or actual.get('quantity') != 1
                    or sum(v.get('related_order_no') == proof['merchant_no'] for v in t['alipay_flows']) != 1
                    or sum(v.get('wsf_order_no') == original['service_no'] for v in t['wanshifu_orders']) != 1):
                continue
            # Preserve the source bill. Feishu receives both original signed lines;
            # the independent comparison uses the verified mobile payment.
            actual['amount_cents'] = amount
            component['source_basis']['installation_original'] = dict(original)
            if service_oid != oid:
                component['actuals'].append(actual)
                component['source_basis']['service_order_no'] = service_oid
                for line in n.n['actual_cost_evidence']:
                    if line.get('order_id') == oid and line.get('category') == 'install':
                        line.update(coverage_confirmed=True, payment_confirmed=True, service_order_no=service_oid)
        n.allocate_payment(event, component['id'], amount, component['id'] + ':phone')
        n.n['period_expense_candidates'].remove(candidate)
        n.n['gaps'] = [r for r in n.n['gaps'] if not (
            r.get('code') == 'expense_allocation_required' and r['id'] == 'expense_allocation_required:' + eid)]
        n.n['manual_decisions'].append(dict(source_id=event['source_id'], cash_event_id=eid,
            decision='手机原件核销原安装费，不增加成本', component_id=component['id'],
            service_id=bill['id'], settlement_sha256=proof['settlement_sha256'], amount_cents=amount))


def confirmed_service_payment(tables, order, category, actual, cutoff):
    """Honor a saved explicit amount decision bound to one exact outgoing flow.

    A matched payment alone is not proof of final service cost. Require the
    original user confirmation, saved amount, order and transaction to agree.
    """
    patterns = {'logistics': r'(?:运费|物流费)', 'packing': r'打包费', 'install': r'安装费'}
    if category not in patterns or type(actual) is not int or actual <= 0:
        return None
    note = str(order.get('remark') or '')
    oid = str(order.get('order_no') or '')
    confirmations = re.findall(r'用户确认[^\n]*', note)
    matching = [line for line in confirmations
        if not any(token in line for token in ('待核','未确认','取消','暂估','不对','错误','退款'))
        and {cents(amount) for amount in re.findall(patterns[category] + r'\s*(\d+(?:\.\d+)?)\s*元', line)} == {actual}]
    refs = {ref for line in matching for ref in re.findall(r'关联支付宝流水\s*(\d{12,40})(?!\d)', line)}
    if len(refs) != 1:
        return None
    ref = next(iter(refs))
    rows = [r for r in tables.get('alipay_flows', []) if str(r.get('transaction_no') or '') == ref]
    if len(rows) != 1:
        return None
    row = rows[0]
    day = iso_day(row.get('transaction_time'))
    recon = {'logistics':'logistics', 'packing':'packing_payment', 'install':'install'}[category]
    if (str(row.get('platform_order_no') or '') != oid or cents(row.get('amount')) != -actual
            or row.get('reconciliation_status') != 'matched' or row.get('reconciliation_type') != recon
            or not day or day > cutoff):
        return None
    if any(str(other.get('order_no') or '') != oid and ref in str(other.get('remark') or '')
           for other in tables.get('orders', [])):
        return None
    return {'source':'saved_user_confirmation_and_exact_payment',
            'source_ids':[f'orders:{order["id"]}', f'alipay_flows:{row["id"]}'],
            'cash_event_id':f'alipay:{row["id"]}', 'transaction_no':ref,
            'coverage':'confirmed_service_total_equals_saved_actual_and_unique_order_payment'}


def capture_material_reviews(db, tables):
    """Freeze resolved, non-posting material credits, without account or payee text."""
    from sqlalchemy import select
    from app.models.exception import DataException
    from app.models.supplier_bill import SupplierBillPayment
    from app.services.unified_finance_hash import canonical_digest
    refs = {r.get("alipay_flow_no") for r in tables.get("part_purchases", []) if r.get("alipay_flow_no") and "榉木采购" in str(r.get("material_name"))}
    flows = {str(f["id"]): f for f in tables.get("alipay_flows", []) if f.get("transaction_no") in refs}
    if not flows:
        return []
    alerts = db.scalars(select(DataException).where(DataException.source_table == "alipay_flows",
        DataException.exception_type == "finance_flow_review", DataException.source_pk.in_(flows))
        .order_by(DataException.id)).all()
    counts = Counter(x.source_pk for x in alerts)
    if not alerts:
        return []
    from sqlalchemy import inspect
    if not inspect(db.connection()).has_table(SupplierBillPayment.__tablename__):
        return []
    used = set(db.scalars(select(SupplierBillPayment.flow_id).where(
        SupplierBillPayment.flow_id.in_([r["id"] for r in flows.values()]))))
    result = []
    for x in alerts:
        f = flows[x.source_pk]
        if (counts[x.source_pk] != 1 or f["id"] in used or x.status != "resolved" or not x.resolved_at
                or not isinstance(x.context, dict)):
            continue
        try:
            ctx = x.context
            phone = ctx["phone_statement_20261203"]
            kind, = [k for k in ("material_offset", "beech_receipt_1231") if k in ctx]
            packet = ctx[kind]
            p = packet["proof"]
            if (type(p.get("pid")) is not int or type(phone["csv_line_end"]) is not int or phone["csv_line_end"] <= 0
                    or p["fid"] != f["id"] or phone["flow_id"] != f["id"]
                    or phone["transaction_no"] != f["transaction_no"] or ctx["transaction_no"] != f["transaction_no"]
                    or phone["phone_status"] != "交易成功" or phone["phone_direction"] != "支出"
                    or cents(phone["amount"]) != cents(f["amount"]) or type(p["amt"]) is not int
                    or p["amt"] <= 0 or -p["amt"] * 100 != cents(f["amount"])):
                continue
            doc = p.get("digest") or p.get("doc")
            docs = [phone["source_sha256"], phone["row_sha256"], doc]
            if kind == "material_offset":
                if packet["posted"] is not False or p["eid"] != x.id:
                    continue
                refs = dict(item_id=p["rid"], settlement_id=p["sid"])
                docs.append(p["mobile_digest"])
            else:
                if (p["posted"] is not False or p["settled"] is not False or p["phone_line"] != phone["csv_line_end"]
                        or not p["sales"] or not all(type(t[2]) is int and t[2] > 0 for t in p["sales"])):
                    continue
                cells = p["cell"].split("、")
                amounts = [t[2] * 100 for t in p["sales"]]
                if (sum(amounts) != p["amt"] * 100 or len(cells) != len(p["images"])
                        or len(cells) not in (1, len(amounts)) or not all(re.fullmatch("G[1-9][0-9]*", c) for c in cells)
                        or type(p["annual_line"]) is not int or p["annual_line"] <= 0):
                    continue
                docs.extend([p["annual"], p["mobile_sha"], *p["images"]])
                refs = dict(month=f"{p['day'][:4]}-{p['month']:02d}", cells=cells, annual_line=p["annual_line"],
                            annual=p["annual"], credits=amounts if len(cells)>1 else [sum(amounts)])
            if not all(isinstance(h,str) and re.fullmatch("[a-f0-9]{64}", h) for h in docs):
                continue
            result.append(dict(flow_id=f["id"], alert_id=x.id, purchase_id=p["pid"], date=p["day"],
                amount_cents=p["amt"]*100, statement=doc, documents=docs, line=phone["csv_line_end"],
                proof=canonical_digest(p), **refs))
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            continue
    return result


def material_offsets(tables, events, proofs, cutoff, occupied=()):
    """Group payments against factory statement credits, never against guessed orders."""
    from app.services.unified_finance_hash import canonical_digest
    required = ("alipay_flows", "part_purchases", "part_returns", "factory_recon_items",
                "factory_settlement_payments", "purchase_cost_links", "purchase_cost_sources",
                "order_accessory_items", "inventory_lock_ledger", "after_sales_payment_links",
                "packing_payment_allocations", "order_settlements", "prepay_ledgers")
    if not proofs or any(not isinstance(tables.get(k), list) for k in required):
        return {}
    flows = tables["alipay_flows"]
    index = {r["id"]: r for r in flows}
    if len(index) != len(flows):
        return {}
    counts = Counter(str(r.get("transaction_no") or "").split("_")[0] for r in flows)
    payments = {r["id"]: r for r in tables.get("factory_settlement_payments", [])}
    items = {r["id"]: r for r in tables.get("factory_recon_items", [])}
    grouped = defaultdict(list)
    for row in tables.get("part_purchases", []):
        for token in set(re.split(r"[;；,，\s]+", str(row.get("alipay_flow_no") or ""))):
            grouped[token.split("_")[0]].append(row)
    linked = {str(r.get("purchase_id")) for k in ("purchase_cost_links", "purchase_cost_sources")
              for r in tables.get(k, [])}
    linked.update(str(r.get("part_purchase_id")) for r in tables.get("order_accessory_items", []))
    linked.update(str(r.get("source_id")) for r in tables.get("inventory_lock_ledger", [])
                  if r.get("source_kind") in ("purchase","part_purchase"))
    returned = {r.get("related_purchase_no") for r in tables.get("part_returns", [])}
    used = set(occupied)
    numbers = set()
    for name, rows in tables.items():
        if name in ("alipay_flows", "part_purchases"):
            continue
        for row in rows:
            for key in ("alipay_flow_no", "pay_no"):
                if row.get(key):
                    numbers.update(token.split("_")[0] for token in re.split(r"[;；,，\s]+", str(row[key])))
            for field in ("alipay_flow_id", "flow_id"):
                if row.get(field):
                    used.add("alipay:"+str(row[field]))
    results, seen = {}, set()
    for proof in proofs:
        try:
            fid = proof["flow_id"]
            f = index[fid]
            number = f["transaction_no"]
            eid = "alipay:"+str(fid)
            event = events[eid]
            day = proof["date"]
            amount = proof["amount_cents"]
            purchase, = grouped[number]
            if (not number or number in numbers or counts[number] != 1 or eid in used
                    or event.get("account_id") != "account:主力号" or event.get("source_id") != f"alipay_flows:{fid}"
                    or event.get("id") != eid or event.get("related_order_id") or event.get("paired_id")
                    or type(amount) is not int or amount <= 0 or purchase.get("alipay_flow_no") != number
                    or not proof.get("documents") or proof.get("statement") not in proof["documents"]
                    or any(not re.fullmatch("[a-f0-9]{64}", h) for h in proof["documents"])
                    or f["account"] != "主力号" or not f.get("counterparty") or f.get("reconciliation_status") != "open"
                    or f.get("reconciliation_type") not in (None,"","boguan_payment","parts")
                    or f.get("platform_order_no") or f.get("related_order_no") or event.get("transfer_id")
                    or event["kind"] != "unclassified" or event["transaction_no"] != number or event["date"] != day
                    or iso_day(day) != day or day > cutoff or event["amount_cents"] != -amount or cents(f["amount"]) != -amount
                    or purchase["id"] != proof["purchase_id"] or str(purchase["id"]) in linked
                    or purchase.get("related_order_no") or purchase.get("tracking_no") or purchase.get("source_file_id")
                    or not purchase.get("purchase_no") or purchase["purchase_no"] in returned
                    or purchase.get("payment_status") not in ("paid", "已付款") or purchase.get("payment_method") != "支付宝"
                    or purchase.get("payment_date") != day or purchase.get("purchase_date") != day
                    or any(cents(purchase[k]) != amount for k in ("amount", "total_amount"))
                    or "freight" not in purchase or (purchase["freight"] is not None and cents(purchase["freight"]) != 0)
                    or day[5:7]+day[8:10]+"榉木采购" not in str(purchase["material_name"])
                    or any(cents(v["amount"]) and cents(v["amount"])>0 and
                           (v.get("counterparty")==f["counterparty"] or number in str(v.get("remark") or "")) for v in flows)):
                continue
            doc = proof["statement"]
            refs = [("payment",fid), ("purchase",purchase["id"]), ("phone",proof["documents"][0],proof["line"])]
            bound = [proof, f, purchase]
            if "item_id" in proof:
                item, pay = items[proof["item_id"]], payments[proof["settlement_id"]]
                month = pay["settlement_month"]
                if (pay["reversed_at"] or pay.get("reversed_by") or (cents(pay["paid_amount"]) or 0) <= 0
                        or item["source"] != "import" or item["resolved"] is not False or item.get("resolution_kind")
                        or item.get("order_no") or item.get("extra_order_no1") or item.get("extra_order_no2")
                        or item["source_file_hash"] != doc or cents(item["settle_price"]) != -amount
                        or "榉木" not in str(item.get("detail")) or not re.match(str(int(month[5:]))+"月",item["source_sheet"])):
                    continue
                bound.extend([item,pay])
                credits = [("factory_recon_items:"+str(item["id"]),amount)]
            else:
                month = proof["month"]
                if (not proof["cells"] or any(not re.fullmatch("G[1-9][0-9]*", c) for c in proof["cells"])
                        or proof["annual"] not in proof["documents"]
                        or any(i.get("source_file_hash") == doc for i in items.values())):
                    continue
                credits = [(f"factory-credit:{doc}:{month}:{c}",v) for c,v in zip(proof["cells"],proof["credits"],strict=True)]
                refs.extend(("annual",proof["annual"],proof["annual_line"]+j) for j in range(len(credits)))
            if (not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])",month) or not day[:7] <= month <= cutoff[:7]
                    or not credits or any(type(v) is not int or v<=0 for _,v in credits)
                    or sum(v for _,v in credits) != amount):
                continue
            refs.append(("phone-row", proof["documents"][1]))
            refs.extend(("credit",k) for k,_ in credits)
            if seen.intersection(refs) or len(set(refs)) != len(refs):
                return {}
            seen.update(refs)
            results[eid] = dict(payment=canonical_digest(bound), documents=proof["documents"], month=month,
                                purchase_id=purchase["id"], credits=credits)
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return results


def clear_material_offsets(n):
    keys = set((n.master or {}).get("material_offset_keys", []))
    if not keys:
        return
    occupied = set(n.claimed_expense_flows) | set(n.budget_cash_ids)
    for payment in n.n["payments"]:
        occupied.add(payment.get("cash_event_id"))
        occupied.update(payment.get("refund_cash_event_ids", []))
    docs = (n.source.get("cash_direction_evidence") or {}).get("documents", {})
    proofs = n.source.get("verified_material_offsets", [])
    if not all(p.get("documents") and (docs.get(p["documents"][0]) or {}).get("verified_original") is True
               for p in proofs):
        return
    offsets = material_offsets(n.tables, n.cash_by_id, proofs, n.as_of, occupied)
    clearing = {}
    for eid, proof in offsets.items():
        if proof['payment'] not in keys:
            continue
        event = n.cash_by_id[eid]
        event['material_offset'] = dict(month=proof['month'], purchase_id=proof['purchase_id'],
            credit_ids=[k for k,_ in proof['credits']], credit_cents=[v for _,v in proof['credits']])
        clearing[eid] = [dict(amount_cents=v, source_id=k, expense_month=proof['month'],
            purchase_id=proof['purchase_id'], category='wood', basis='factory_material_offset',
            order_allocation_confirmed=False) for k,v in proof['credits']]
    n.record_settlement_clearing(clearing)


def capture_rent_reviews(db, flows):
    """Read only structured, resolved rent confirmations within the source transaction."""
    from sqlalchemy import select
    from app.models.exception import DataException
    ids = {str(r["id"]) for r in flows if r.get("reconciliation_type") == "rent"}
    entries = []
    for row in db.scalars(select(DataException).where(
            DataException.source_table == "alipay_flows", DataException.source_pk.in_(ids),
            DataException.exception_type == "finance_flow_review").order_by(DataException.id)):
        ctx = row.context if isinstance(row.context, dict) else {}
        receipt = ctx.get("confirmed_rent") or {}
        phone = ctx.get("phone_statement_20261203") or {}
        if (row.status != "resolved" or not row.resolved_at or not isinstance(receipt, dict)
                or not isinstance(phone, dict) or not isinstance(receipt.get("proof"), dict)):
            continue
        p = receipt["proof"]
        if (str(p.get("fid")) != row.source_pk or p.get("eid") != row.id
                or phone.get("flow_id") != p["fid"] or phone.get("phone_status") != "交易成功"
                or phone.get("phone_direction") != "支出" or not phone.get("transaction_no")
                or phone["transaction_no"] != ctx.get("transaction_no") or receipt.get("cash_posted") is not False
                or type(p.get("amt")) is not int or p["amt"] <= 0 or cents(phone.get("amount")) != -p["amt"]):
            continue
        entries.append(dict(flow_id=p["fid"], alert_id=row.id, amount=p["amt"], scope=p.get("payment_scope"),
            confirmed=p.get("user_confirmed"), annual_rule=p.get("annual_rule"), annual_cents=p.get("annual_cents"),
            document=phone.get("source_sha256"), line=phone.get("csv_line_end"), original=p.get("source"),
            statement=phone.get("row_sha256"), transaction=hashlib.sha256(phone["transaction_no"].encode()).hexdigest()))
    return entries


def rent_receipt_key(row, receipt):
    from app.services.unified_finance_cash_direction import transfer_source_digest
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest([transfer_source_digest(row), receipt])


def clear_annual_rent(n):
    """A confirmed receipt settles only the whole-year accrual. Never assign a payment month as a lease month."""
    keys = set((n.master or {}).get("rent_receipt_keys", ()))
    if not keys:
        return
    docs = (n.source.get("cash_direction_evidence") or {}).get("documents", {})
    flows = n.tables.get("alipay_flows", [])
    bank = {r["id"]:r for r in flows}
    proofs = n.source.get("verified_rent_evidence", [])
    approved = {p["flow_id"]:p for p in proofs}
    if (len(approved) != len(proofs) or len(bank) != len(flows)
            or len({p["alert_id"] for p in proofs}) != len(proofs)
            or len({p["statement"] for p in proofs}) != len(proofs)
            or len({(p["document"],p["line"]) for p in proofs}) != len(proofs)):
        return
    _, refs = _automatic_spend_mirrors(n.tables)
    numbers = Counter(str(r.get("transaction_no") or "").split("_")[0] for r in flows)
    refs = set(refs) | {r.get("pay_no") for k in ("order_settlements","prepay_ledgers") for r in n.tables.get(k, [])}
    occupied = {r.get("flow_id") or r.get("alipay_flow_id")
                for k in ("supplier_bill_payments","packing_payment_allocations","after_sales_payment_links")
                for r in n.tables.get(k, [])}
    used = {r.get("cash_event_id") for r in n.n["payments"]}
    used.update(v for r in n.n["payments"] for v in r.get("refund_cash_event_ids", []))
    used.update((r.get("source_basis") or {}).get("payment_cash_id") for r in n.n["components"])
    groups = defaultdict(list)
    for fid, proof in approved.items():
        row = bank.get(fid, {})
        eid = f"alipay:{fid}"
        evt = n.cash_by_id.get(eid, {})
        tx = row.get("transaction_no")
        day = evt.get("date") or ""
        if (not evt or not re.fullmatch(r"[0-9]{20,40}", str(tx)) or tx in refs or numbers[tx] != 1
                or row.get("reconciliation_type") != "rent" or row.get("reconciliation_status") != "open"
                or row.get("platform_order_no") or row.get("related_order_no") or not row.get("counterparty")
                or row.get("account") != "主力号" or evt.get("account_id") != "account:主力号"
                or evt.get("kind") != "unclassified" or evt.get("transaction_no") != tx
                or evt.get("source_category") != "rent" or evt.get("source_id") != f"alipay_flows:{fid}"
                or evt.get("amount_cents") != -proof["amount"] or cents(row.get("amount")) != -proof["amount"]
                or evt.get("direction_basis") or evt.get("transfer_id") or eid in used or fid in occupied
                or eid in n.budget_cash_ids or day != iso_day(row.get("transaction_time"))
                or docs.get(proof["document"],{}).get("verified_original") is not True
                or not all(re.fullmatch(r"[0-9a-f]{64}",str(proof[k])) for k in ("document","original","statement"))
                or hashlib.sha256(tx.encode()).hexdigest() != proof["transaction"]
                or not isinstance(proof["scope"],list) or not proof["scope"] or fid not in proof["scope"]
                or any(type(i) is not int for i in proof["scope"]) or type(proof["line"]) is not int or proof["line"] < 1
                or not proof["confirmed"] or proof["confirmed"] != iso_day(proof["confirmed"])
                or rent_receipt_key(row, proof) not in keys):
            continue
        if any(cents(r.get("amount")) and cents(r["amount"]) > 0 and r.get("account")==row["account"]
               and (r.get("counterparty")==row["counterparty"] or tx in str(r.get("remark") or "")) for r in flows):
            continue
        candidates = [v for v in n.n["period_expense_candidates"] if v.get("cash_event_id")==eid]
        gaps = [v for v in n.n["gaps"] if v.get("id")=="expense_allocation_required:"+eid]
        if (len(candidates) != 1 or len(gaps) != 1 or gaps[0].get("month") != day[:7]
                or gaps[0].get("code") != "expense_allocation_required" or gaps[0].get("reserve_cents") is not None
                or candidates[0] != dict(id="cash-cost:"+str(fid), month=day[:7], category="房租",
                    source_id=evt["source_id"], cash_event_id=eid, amount_cents=proof["amount"],
                    deduplication_confirmed=False, treatment="existing_cost_reserve_pending_allocation")):
            continue
        groups[day[:4]].append((proof, candidates[0], gaps[0]))
    for year, items in groups.items():
        fixed = [x for x in n.n["fixed_expenses"] if x["category"] in ("房租","rent")
                 and x["start_month"] <= year+"-12" and x["end_month"] >= year+"-01"]
        if len(fixed) != 1:
            continue
        annual = fixed[0]
        group = sorted(p["flow_id"] for p,_,_ in items)
        if (annual.get("frequency") != "total" or annual.get("source") != "system_settings.fin_fixed_cost_items"
                or annual["start_month"] != year+"-01" or annual["end_month"] != year+"-12"
                or annual.get("active_from_month") != annual["start_month"]
                or annual.get("active_until_month") != annual["end_month"]
                or annual["amount_cents"] != n.master["rent"]
                or sum(p["amount"] for p,_,_ in items) > annual["amount_cents"]
                or any(sorted(p["scope"]) != group or p["annual_rule"] != annual["rule_version"]
                       or p["annual_cents"] != annual["amount_cents"] for p,_,_ in items)):
            continue
        for p,candidate,gap in items:
            n.cash_by_id[candidate["cash_event_id"]]["annual_rent_id"] = annual["id"]
            candidate.update(deduplication_confirmed=True, treatment="confirmed_annual_rent",
                evidence=dict(fixed_id=annual["id"], alert_id=p["alert_id"], document=p["document"], line=p["line"]))
            n.n["gaps"].remove(gap)


def tax_cash_evidence(tables, cash_events, components, verified=None, claimed=()):
    """Sales-tax payments consume the same period's retained tax provision.

    This does not declare the tax bill final or replace any order cost. Other
    taxes (stamp duty, penalties, etc.) cannot borrow a sales-tax provision.
    """
    flows = {f'alipay:{r["id"]}': r for r in tables.get('alipay_flows', [])}
    pools = defaultdict(list)
    remaining = {}
    for c in components:
        basis = c.get("source_basis") or {}
        historical = (basis.get("rule") == "saved_historical_expense_detail_v1"
                      and basis.get("sales_order_linked") is True
                      and basis.get("rate_key") == "fin_tax_rate"
                      and str(c.get("id", "")).startswith("historical-expense:"))
        if c.get("category") == "tax" and (c.get("order_id") or historical):
            value = max(c.get('estimate_cents') or 0, c.get('conservative_cents') or 0)
            pools[c['month']].append(c['id'])
            remaining[c['id']] = value
    from app.services.sales_tax_payment import period, scope as months_for
    result = {}
    numbers = Counter(r.get("transaction_no") for r in flows.values())
    # Match narrow month receipts first. A quarterly payment made earlier
    # must not exhaust that month's provision while other months are unused.
    def order(e):
        row = flows.get(e["id"], {})
        return ("季度" in str(row.get("remark") or ""), e.get("date") or "", e["id"])

    for event in sorted(cash_events, key=order):
        row = flows.get(event["id"], {})
        text = str(row.get("remark") or "")
        ref = row.get("transaction_no")
        if (row.get("reconciliation_type") != "tax" or event["amount_cents"] >= 0
                or event["id"] in claimed or event["id"] in result or event.get("kind") == "internal_transfer"
                or not ref or numbers[ref] != 1 or row.get("related_order_no")):
            continue
        proof = (verified or {}).get(str(row["id"]))
        if proof is False:
            continue
        key = period(text, event.get("date"), confirmed=bool(proof))
        if not key or (proof and (proof["period"] != key or proof["paid_on"] != event["date"]
                or proof["amount_cents"] != -event["amount_cents"] or row.get("account") != "主力号")):
            continue
        scope = months_for(key)
        ids = sorted(key for month in scope for key in pools[month])
        covered = min(-event['amount_cents'], sum(remaining[key] for key in ids))
        if not covered:
            continue
        left = covered
        for key in ids:
            used = min(left, remaining[key]); remaining[key] -= used; left -= used
        result[event['id']] = [{'amount_cents': covered, 'source_id': event['source_id'],
            'category': 'tax', 'basis': 'explicit_sales_tax_period_existing_order_provision',
            'scope_months': scope, 'component_ids': ids, 'order_allocation_confirmed': False}]
    return result


def settlement_cash_evidence(tables, cash_events):
    """Return evidenced cash portions, never guessed per-order allocations.

    Exact ledger transaction references work for partial and multi-payment
    batches. Net cash need not equal gross woodworking: original batches can
    contain material offsets, credits and prior-year liabilities.
    """
    events = {e['source_id']: e for e in cash_events}
    flows = {r['id']: r for r in tables.get('alipay_flows', [])}
    by_number = defaultdict(list)
    for row in flows.values():
        event = events.get(f'alipay_flows:{row["id"]}')
        if event and event['amount_cents'] < 0 and event['kind'] != 'internal_transfer':
            by_number[str(row.get('transaction_no') or '')].append(event)
    factory_rows = defaultdict(list)
    for row in tables.get('factory_orders', []):
        if not row.get('voided_at') and row.get('payment_status') == 'paid':
            factory_rows[row.get('settlement_payment_id')].append(row)
    result = defaultdict(list)
    batch_selections = []
    for payment in tables.get('factory_settlement_payments', []):
        if payment.get('reversed_at') or not factory_rows[payment['id']]:
            continue
        amount = cents(payment.get('paid_amount'))
        if amount is None or amount <= 0:
            continue
        numbers = sorted(set(re.split(r'[;；,，\s]+', str(payment.get('alipay_flow_no') or ''))) - {''})
        selected = [by_number[n][0] for n in numbers if len(by_number[n]) == 1]
        # A reference to a bigger cash transaction proves at most the batch's
        # recorded part. Ambiguous multi-account references do not qualify.
        if len(selected) != len(numbers) or not selected:
            continue
        cash_total = -sum(e['amount_cents'] for e in selected)
        if len(selected) > 1 and cash_total != amount:
            continue
        for event in selected:
            result[event['id']].append({
                'amount_cents': min(-event['amount_cents'], amount),
                'source_id': f'factory_settlement_payments:{payment["id"]}',
                'expense_month': payment.get('settlement_month'), 'category': 'wood',
                'basis': 'existing_unreversed_paid_factory_batch_exact_cash_reference',
                'order_allocation_confirmed': False,
            })
        batch_selections.append((payment, selected))
    # Recover installments only when the complete group balances exactly to an
    # existing batch. A month word alone never proves that money was settled.
    explicit = set(result)
    flow_by_event = {f'alipay:{r["id"]}': r for r in flows.values()}
    for payment, selected in batch_selections:
        month = str(payment.get('settlement_month') or '')
        if not re.fullmatch(r'\d{4}-\d{2}', month):
            continue
        counterparties = {flow_by_event[e['id']].get('counterparty') for e in selected} - {None, ''}
        accounts = {e['account_id'] for e in selected if e.get('account_id')}
        if len(counterparties) != 1 or len(accounts) != 1:
            continue
        candidates = list(selected)
        for event in cash_events:
            if event['id'] in explicit or event['amount_cents'] >= 0 or event['kind'] == 'internal_transfer':
                continue
            row = flow_by_event.get(event['id'], {})
            text = str(row.get('remark') or '')
            day = event.get('date', '')
            if (event.get('account_id') not in accounts or row.get('counterparty') not in counterparties
                    or row.get('reconciliation_type') != 'factory_payment'
                    or not day.startswith(month[:4]) or day[:7] < month
                    or not re.search(r'(?<!\d)' + str(int(month[-2:])) + r'月货款', text)
                    or any(w in text for w in ('打包', '运费', '维修', '美容', '样品', '材料'))):
                continue
            candidates.append(event)
        if -sum(e['amount_cents'] for e in candidates) != cents(payment.get('paid_amount')):
            continue
        for event in candidates:
            if event['id'] in explicit:
                continue
            result[event['id']].append({'amount_cents': -event['amount_cents'],
                'source_id': f'factory_settlement_payments:{payment["id"]}',
                'expense_month': month, 'category': 'wood',
                'basis': 'same_supplier_account_explicit_month_installments_balance_to_recorded_batch',
                'group_cash_event_ids': [e['id'] for e in candidates],
                'order_allocation_confirmed': False})
            explicit.add(event['id'])
    packing_by_month = defaultdict(list)
    for bill in tables.get('packing_bills', []):
        value = cents(bill.get('packing_fee'))
        if not bill.get('excluded') and value is not None and value >= 0:
            packing_by_month[bill.get('bill_month')].append((bill, value))
    for row in tables.get('packing_payment_allocations', []):
        event = events.get(f'alipay_flows:{row.get("alipay_flow_id")}')
        value = cents(row.get('amount'))
        bills = packing_by_month[row.get('bill_month')]
        if (not event or event['kind'] == 'internal_transfer' or value is None or value <= 0
                or value > -event['amount_cents'] or not bills):
            continue
        result[event['id']].append({'amount_cents': value,
            'source_id': f'packing_payment_allocations:{row["id"]}',
            'expense_month': row.get('bill_month'), 'category': 'packing',
            'basis': 'existing_packing_payment_allocation_and_original_monthly_bill',
            'order_allocation_confirmed': False})
    # Never allow inconsistent ledger links to consume more than the real cash.
    cash_by_id = {e['id']: e for e in cash_events}
    safe = {}
    for key, rows in result.items():
        cash = -cash_by_id[key]['amount_cents']
        if sum(r['amount_cents'] for r in rows) <= cash:
            safe[key] = rows
        elif all(r['basis'] == 'existing_unreversed_paid_factory_batch_exact_cash_reference' for r in rows):
            # Several original batches can share a net transfer while gross
            # settlement amounts include material credits. Only cash identity
            # is cleared; do NOT invent how much credit belongs to each order.
            safe[key] = [{'amount_cents': cash, 'category': 'wood',
                'source_ids': [r['source_id'] for r in rows],
                'basis': 'shared_exact_factory_payment_reference_allocation_unresolved',
                'recorded_batch_parts': rows, 'order_allocation_confirmed': False}]
    return safe


def clear_salary_receipts(n):
    """Attach an original receipt to exactly one existing staff-month, never create payroll."""
    from app.services.unified_finance_hash import canonical_digest
    packet = n.source.get('cash_direction_evidence') or {}
    receipts = packet.get('salary_receipts', [])
    if not receipts:
        return
    if (packet.get('schema') != 'panse.phone-repayment-evidence.v1'
            or packet.get('salary_digest') != canonical_digest(receipts)):
        raise ValueError('salary_receipt_digest')
    for fields in (('flow_id',), ('transaction_no',), ('staff_id','month'), ('document_sha256','source_line')):
        if len({tuple(r[k] for k in fields) for r in receipts}) != len(receipts):
            raise ValueError('salary_receipt_duplicate')

    tables = n.tables
    archives = Counter(r.get('file_hash') for r in tables.get('imported_files', []) if r.get('kind') == 'alipay')
    flows = tables.get('alipay_flows', [])
    numbers = Counter(str(f.get('transaction_no') or '').partition('_')[0] for f in flows)
    linked, references = set(), set()
    for table, records in tables.items():
        if table == 'alipay_flows' or not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            linked.update((record.get('flow_id'), record.get('alipay_flow_id')))
            if record.get('alipay_flow_no'):
                references.add(str(record['alipay_flow_no']))
    tz = timezone(timedelta(hours=8))

    def local(stamp):
        try:
            stamp = datetime.fromisoformat(str(stamp))
        except ValueError:
            return None
        return stamp.astimezone(tz).replace(tzinfo=None) if stamp.tzinfo else stamp

    for proof in receipts:
        sha, line = proof['document_sha256'], proof['source_line']
        month, amount, tx = proof['month'], proof['amount_cents'], proof['transaction_no']
        stamp = local(proof['timestamp'])
        if (not re.fullmatch('[a-f0-9]{64}', sha) or type(line) is not int or line < 1
                or type(amount) is not int or amount <= 0 or type(proof['flow_id']) is not int
                or not re.fullmatch('[0-9]{32}', tx) or numbers[tx] != 1
                or proof['state'] != '交易成功' or proof['direction'] != '支出'
                or not stamp or stamp != local(proof['recorded'])
                or not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])',month)
                or stamp.strftime('%Y') != month[:4] or stamp.strftime('%Y-%m') < month):
            continue
        if proof['source'] == 'phone':
            if (packet.get('documents', {}).get(sha) or {}).get('verified_original') is not True:
                continue
        elif proof['source'] != 'archive' or archives[sha] != 1:
            continue
        matches = [f for f in flows if f['id'] == proof['flow_id']]
        if len(matches) != 1:
            continue
        flow = matches[0]
        memo = proof['memo']
        label = str(int(month[-2:])) + '月工资'
        if (memo not in (label, '转账到银行卡-' + label)
                or flow.get('remark') not in (memo, memo+' '+memo)
                or flow.get('transaction_no') != tx or flow.get('account') != '主力号'
                or local(flow.get('transaction_time')) != stamp or flow.get('platform_order_no')
                or flow.get('related_order_no') or proof.get('merchant_no')
                or flow.get('transaction_type') != '即时到账交易' or flow.get('reconciliation_type') != 'salary'
                or flow.get('reconciliation_status') != 'open' or cents(flow.get('amount')) != -amount):
            continue

        def recipient(row, name):
            party = row.get('counterparty') or ''
            return bool(name and (party == name or party.endswith(('('+name+')','（'+name+'）'))))

        staff = [s for s in tables.get('staff_salaries', []) if recipient(flow, s.get('name'))]
        if len(staff) != 1 or staff[0]['id'] != proof['staff_id']:
            continue
        name = staff[0]['name']
        fixed = [r for r in n.n['fixed_expenses'] if r['id'] == 'salary:'+str(proof['staff_id'])
                 and r['start_month'] <= month <= r['end_month'] and r['amount_cents'] == amount]
        # Even another receipt missing from the evidence packet can make this month ambiguous.
        if (len(fixed) != 1 or any(f['id'] != flow['id'] and recipient(f, name)
                and re.search(r'(?<![0-9])0?' + label, f.get('remark') or '')
                and (not local(f.get('transaction_time')) or local(f['transaction_time']).year == stamp.year)
                for f in flows)):
            continue
        component = 'fixed:' + fixed[0]['id'] + ':' + month
        eid = 'alipay:' + str(flow['id'])
        event = n.cash_by_id.get(eid)
        if (not event or event.get('source_category') != 'salary' or event.get('transfer_id')
                or event.get('direction_basis') or event.get('other_store_shares')
                or event['amount_cents'] != -amount or event['date'] != stamp.date().isoformat()
                or eid in n.claimed_expense_flows or eid in n.budget_cash_ids or 'payment:'+eid in n.payment_ids
                or any(a['component_id'] == component for a in n.n['allocations'])
                or any(r.get('payee') == name and str(r.get('payment_date'))[:7] == month
                       for r in tables.get('outsourcing_expenses', []))
                or flow['id'] in linked or any(tx in ref for ref in references)):
            continue
        n.allocate_payment(event, component, amount, component+':receipt')
        n.claimed_expense_flows.add(eid)
        n.n['manual_decisions'].append(dict(source_id=event['source_id'], cash_event_id=eid,
            decision='原件与工资所属月和人员档案一致，核销原工资', component_id=component,
            document_sha256=sha, source_line=line, amount_cents=amount))


def capture_freight_reviews(db):
    """Freeze explicit accounts-payable decisions without copying phone numbers or notes."""
    from sqlalchemy import select
    from app.models.exception import DataException
    from app.models.supplier_bill import SupplierBillPayment
    from app.services.unified_finance_hash import canonical_digest

    used = set(db.scalars(select(SupplierBillPayment.flow_id)))
    rows = db.scalars(select(DataException).where(
        DataException.source_table == "alipay_flows", DataException.status == "resolved",
        DataException.exception_type == "finance_flow_review").order_by(DataException.id))
    proofs = []
    for row in rows:
        ctx = row.context if isinstance(row.context, dict) else {}
        try:
            review = ctx["freight_payment_review"]
            proof = review["proof"]
            phone = ctx["phone_statement_20261203"]
            fid = proof["flow_id"]
            if (type(fid) is not int or fid in used or str(fid) != row.source_pk or not row.resolved_at
                    or not row.resolved_by or review["posted"] is not False or proof["posted"] is not False
                    or proof["order_allocation_confirmed"] is not False or phone["flow_id"] != fid
                    or phone["phone_status"] != "交易成功" or phone["phone_direction"] != "支出"
                    or phone["transaction_no"] != ctx["transaction_no"] or not phone["transaction_no"]
                    or phone["source_sha256"] != proof["phone_sha"] or phone["csv_line_end"] != proof["phone_line"]
                    or not re.fullmatch("[a-f0-9]{64}", phone["row_sha256"])
                    or cents(phone["amount"]) != -proof["amount_cents"]):
                continue
            proofs.append(dict(proof=proof, alert_id=row.id, phone_row=phone["row_sha256"],
                               transaction=canonical_digest(phone["transaction_no"])))
        except (KeyError, TypeError, ValueError):
            continue
    return proofs


def freight_split_key(review, flow):
    """Bind the approved original cells and the corresponding payment to one parameter version."""
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest([review, {k: flow.get(k) for k in (
        "id", "account", "transaction_no", "transaction_time", "amount", "counterparty", "remark",
        "related_order_no", "platform_order_no", "reconciliation_type", "reconciliation_status")}])


def clear_freight_splits(n):
    from app.services.unified_finance_hash import canonical_digest
    keys = set((n.master or {}).get("freight_split_keys", []))
    reviews = n.source.get("verified_freight_splits") or []
    if not keys or not reviews:
        return
    docs = (n.source.get("cash_direction_evidence") or {}).get("documents") or {}
    required = ("alipay_flows", "imported_files", "logistics_bills", "after_sales_payment_links",
                "packing_payment_allocations", "part_purchases", "daily_operations", "order_settlements",
                "factory_settlement_payments", "prepay_ledgers")
    if any(not isinstance(n.tables.get(k), list) for k in required):
        return
    used = set(n.claimed_expense_flows) | set(n.budget_cash_ids)
    for p in n.n["payments"]:
        used.add(p.get("cash_event_id"))
        used.update(p.get("refund_cash_event_ids", []))
    used.update(r.get("cash_event_id") for r in n.n["period_expense_candidates"])
    linked = set()
    for name, rows in n.tables.items():
        if name == "alipay_flows":
            continue
        for r in rows:
            for field in ("alipay_flow_id", "flow_id"):
                if r.get(field):
                    used.add("alipay:" + str(r[field]))
            for field in ("alipay_flow_no", "pay_no"):
                if r.get(field):
                    linked.update(v.split("_")[0] for v in re.split(r"[;；,，\s]+", str(r[field])))
    files = {r["id"]: r for r in n.tables["imported_files"]}
    flows = n.tables["alipay_flows"]
    count, candidates = Counter(), []
    for review in reviews:
        try:
            p = review["proof"]
            fid, amount, carrier = p["flow_id"], p["amount_cents"], p["carrier"]
            eid = "alipay:" + str(fid)
            event = n.cash_by_id[eid]
            flow, = [f for f in flows if f["id"] == fid]
            tx = flow["transaction_no"]
            number = flow.get("related_order_no")
            lines, months = p["statement_lines"], p["owner_confirmed_months"]
            bank = p["bank_refs"]
            hashes = p["source_hashes"]
            ids = [line["archive"] for line in lines]
            if (eid in used or not tx or tx in linked or not carrier or not flow.get("counterparty")
                    or freight_split_key(review, flow) not in keys or canonical_digest(tx) != review["transaction"]
                    or p["posted"] is not False or p["order_allocation_confirmed"] is not False
                    or flow["account"] != "主力号" or flow.get("platform_order_no")
                    or flow["reconciliation_status"] != "open" or flow["reconciliation_type"] != "logistics"
                    or event["account_id"] != "account:主力号" or event["transaction_no"] != tx
                    or event["kind"] != "unclassified" or event["source_category"] != "logistics"
                    or event.get("transfer_id") or event["source_id"] != f"alipay_flows:{fid}"
                    or type(amount) is not int or amount <= 0 or event["amount_cents"] != -amount
                    or cents(flow["amount"]) != -amount or event["date"] != p["payment_date"]
                    or event["date"] > n.as_of or iso_day(flow["transaction_time"]) != event["date"]
                    or len([f for f in flows if str(f.get("transaction_no")).split("_")[0] == tx
                            or number and number == f.get("related_order_no")]) != 1
                    or docs.get(p["phone_sha"], {}).get("verified_original") is not True
                    or not bank or len(lines) < 2 or [l["month"] for l in lines] != months
                    or len(set(months)) != len(lines) or len(set(bank + ids)) != len(bank + ids)
                    or set(hashes) != set(map(str, bank + ids)) or len(set(hashes.values())) != len(hashes)
                    or any(files[i]["file_hash"] != hashes[str(i)] or not re.fullmatch("[a-f0-9]{64}", hashes[str(i)])
                           or files[i]["kind"] != ("alipay" if i in bank else "logistics") for i in bank + ids)):
                continue
            evidence, claims = [], [eid, review["phone_row"]]
            for line in lines:
                month, cell, file_id, value = (line[k] for k in ("month", "cell", "archive", "amount_cents"))
                if (not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) or month > event["date"][:7]
                        or not re.fullmatch("[A-Z]{1,3}[1-9][0-9]*", cell) or type(value) is not int or value <= 0
                        or not any(r.get("carrier") == carrier and str(r.get("bill_date"))[:7] == month
                                   for r in n.tables["logistics_bills"])):
                    raise ValueError("承运商账期缺失")
                claims.extend([(carrier, month), hashes[str(file_id)]])
                evidence.append(dict(source_id=f"imported_files:{file_id}:{cell}", expense_month=month,
                    amount_cents=value, category="logistics", basis="carrier_statement_total",
                    order_allocation_confirmed=False))
            if sum(row["amount_cents"] for row in evidence) != amount:
                continue
            candidates.append((eid, evidence, claims))
            count.update(claims)
        except (TypeError, ValueError, KeyError):
            continue
    for eid, evidence, claims in candidates:
        if all(count[key] == 1 for key in claims):
            n.cash_by_id[eid]["freight_split"] = [dict(line) for line in evidence]
            n.record_settlement_clearing({eid: evidence})


def factory_group_key(tables, group, documents):
    """Freeze the actual transfers, statement and any existing batch, without exporting payees."""
    from app.services.unified_finance_hash import canonical_digest
    keys = {p["flow"] for p in group["lines"]}
    flows = [{k: f.get(k) for k in ("id", "transaction_no", "transaction_time", "account", "amount",
              "counterparty", "reconciliation_type", "reconciliation_status", "remark")}
             for f in tables["alipay_flows"] if f["id"] in keys]
    return canonical_digest([group, documents, sorted(flows, key=lambda r: r["id"]),
        [r for r in tables["factory_reconciliations"] if r["id"] == group.get("recon")],
        [r for r in tables["factory_settlement_payments"] if r["id"] == group.get("batch")]])


def clear_factory_groups(n):
    """Match reviewed installments to a single supplier statement, never write per-order costs."""
    facts = (n.master or {}).get("factory_groups") or []
    if not facts:
        return
    from app.services.unified_finance_cost_policy import digest
    if digest(facts) != n.master.get("factory_group_digest"):
        return
    t = n.tables
    required = ("alipay_flows", "factory_reconciliations", "factory_settlement_payments",
                "factory_recon_items", "supplier_bill_payments", "part_purchases", "after_sales_payment_links",
                "packing_payment_allocations", "daily_operations", "imported_files", "order_settlements")
    if any(not isinstance(t.get(k), list) for k in required):
        return
    occupied = set(n.claimed_expense_flows) | set(n.budget_cash_ids)
    prior = {r["cash_event_id"]: r for r in n.n["period_expense_candidates"] if r.get("cash_event_id")}
    occupied.update(prior)
    for payment in n.n["payments"]:
        occupied.add(payment.get("cash_event_id"))
        occupied.update(payment.get("refund_cash_event_ids", []))
    references = defaultdict(list)
    for name, rows in t.items():
        if name == "alipay_flows":
            continue
        for r in rows:
            for field in ("alipay_flow_id", "flow_id"):
                if r.get(field):
                    occupied.add("alipay:" + str(r[field]))
            for field in ("alipay_flow_no", "pay_no"):
                for number in re.split(r"[;；,，\s]+", str(r.get(field) or "")):
                    if number:
                        references[number.split("_")[0]].append((name, r))
    by_id = {r["id"]: r for r in t["alipay_flows"]}
    numbers = Counter(str(f.get("transaction_no")).split("_")[0] for f in t["alipay_flows"])
    docs = (n.source.get("cash_direction_evidence") or {}).get("documents", {})
    groups, claims = [], Counter()
    for fact in facts:
        try:
            g, documents = fact["group"], fact["documents"]
            lines, month, statement = g["lines"], g["month"], g["statement"]
            total, discount, balance = g["total"], g["discount"], g["balance"]
            if (not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month) or len(lines) < 2
                    or any(type(v) is not int or v < 0 for v in (total, discount, balance))
                    or g["verified"] is not True or len(set(documents)) != 2
                    or set(documents) != {statement, g["bank"]}
                    or fact["payment"] != factory_group_key(t, g, documents)
                    or sum(p["cents"] for p in lines) + balance + discount != total):
                continue
            rows = [by_id[p["flow"]] for p in lines]
            ids = {r["transaction_no"] for r in rows}
            if (len(ids) != len(lines) or not rows[0].get("counterparty")
                    or len({(r["account"], r["counterparty"]) for r in rows}) != 1):
                continue
            batch, recon = g.get("batch"), g.get("recon")
            key = [(statement, month), ("statement", statement)]
            booked = [p for p in t["factory_settlement_payments"] if p["settlement_month"] == month]
            label = month[:4] + "年" + str(int(month[-2:])) + "月"
            ledgers = [r for r in t["factory_reconciliations"] if str(r.get("billing_period")).startswith(label)]
            tail = None
            if batch and recon:
                b, = booked
                ledger, = ledgers
                tail = b["alipay_flow_no"]
                refs = re.split(r"[;；,，\s]+", ledger["alipay_flow_no"])
                if (b["id"] != batch or b.get("reversed_at") or tail not in ids or balance
                        or ledger["id"] != recon or ledger["status"] != "balanced"
                        or len(refs) != len(ids) or set(refs) != ids
                        or cents(ledger["paid_amount"]) != total - discount
                        or cents(ledger["bill_amount"]) != total or cents(ledger["diff_amount"]) != discount
                        or cents(b["paid_amount"]) != total - discount
                        or docs.get(g["bank"], {}).get("verified_original") is not True):
                    continue
            elif (batch or recon or booked or ledgers or discount or not balance
                  or not any(r["kind"] == "alipay" and r["file_hash"] == g["bank"] for r in t["imported_files"])):
                continue
            if not batch:
                parts = Counter()
                for p in lines:
                    parts[p["cell"]] += p["cents"]
                if dict(parts) != g["cells"]:
                    continue
            evidence = {}
            for row, p in zip(rows, lines, strict=True):
                tx, amount = row["transaction_no"], p["cents"]
                eid = "alipay:" + str(row["id"])
                ev = n.cash_by_id[eid]
                key.extend([eid, (g["bank"], p["bank_line"])])
                if (not tx or numbers[tx] != 1 or type(amount) is not int or amount <= 0
                        or type(p["bank_line"]) is not int or p["bank_line"] <= 0
                        or row.get("wallet_recipient_conflict") or row.get("related_order_no") or row.get("platform_order_no")
                        or row["reconciliation_type"] != "factory_payment" or row["reconciliation_status"] != "open"
                        or ev.get("transfer_id") or ev["kind"] != "unclassified" or not row["account"]
                        or ev["account_id"] != "account:" + row["account"] or ev["source_category"] != "factory_payment"
                        or cents(row["amount"]) != -amount or ev["amount_cents"] != -amount
                        or ev["transaction_no"] != tx or ev["source_id"] != "alipay_flows:" + str(row["id"])
                        or iso_day(row["transaction_time"]) != ev["date"] or ev["date"][:7] < month
                        or ev["date"] > n.as_of or ev["date"] != p["date"]):
                    raise ValueError("工厂付款与原件不符")
                if tx == tail:
                    if any(not ((name == "factory_reconciliations" and link["id"] == recon)
                                or (name == "factory_orders" and link.get("settlement_payment_id") == batch)
                                or (name == "factory_settlement_payments" and link["id"] == batch))
                           for name, link in references[tx]):
                        raise ValueError("尾款另有归属")
                    old = prior[eid]
                    proof, = old["evidence"]
                    if (old["amount_cents"] != amount or proof["source_id"] != f"factory_settlement_payments:{batch}"
                            or proof["amount_cents"] != amount or proof["expense_month"] != month):
                        raise ValueError("已抵尾款不符")
                    continue
                if eid in occupied or any(name != "factory_reconciliations" or link["id"] != recon
                                          for name, link in references[tx]):
                    raise ValueError("本笔工厂款已用")
                if recon:
                    item, = [r for r in t["factory_recon_items"] if r["id"] == p["item"]]
                    if item["source_file_hash"] != statement or cents(item["settle_price"]) != -amount:
                        raise ValueError("预付原单不符")
                    key.append(("item", item["id"]))
                    ref = "factory_recon_items:" + str(item["id"])
                else:
                    if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d*", p["cell"]):
                        raise ValueError("工厂原单位置缺失")
                    ref = "工厂单" + p["cell"] + "/" + str(row["id"])
                evidence[eid] = dict(source_id=month + " " + ref, expense_month=month,
                    amount_cents=amount, category="wood", basis="verified_factory_installment",
                    order_allocation_confirmed=False)
            claims.update(key)
            groups.append((key, evidence))
        except (KeyError, TypeError, ValueError):
            continue
    for key, proof in groups:
        if all(claims[k] == 1 for k in key):
            for eid, part in proof.items():
                n.cash_by_id[eid]["factory_installment"] = dict(part)
            n.record_settlement_clearing({eid: [p] for eid, p in proof.items()})
