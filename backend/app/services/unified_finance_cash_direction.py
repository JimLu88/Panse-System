"""Original phone-bill evidence corrects cash direction, never posts a second fee."""
import re
from collections import Counter
from datetime import datetime, timezone, timedelta

from app.services.unified_finance_pricing import money_cents


_CHINA = timezone(timedelta(hours=8))


def is_balance_withdrawal(original):
    """A neutral receipt is a debit only with the explicit successful balance withdrawal fields."""
    return (original.get('交易分类') == '账户存取'
            and original.get('商品说明') == '提现-实时提现'
            and original.get('收/支') == '不计收支'
            and original.get('收/付款方式') == '余额'
            and original.get('交易状态') == '交易成功')


def _withdrawal_time(entry, row, recorded):
    original = entry['original']
    timestamp = original.get('交易时间')
    if not isinstance(timestamp, str) or len(timestamp) != 19:
        return None
    stamp = datetime.fromisoformat(timestamp)
    if stamp.tzinfo is not None or not recorded:
        return None
    # Old local-time-as-UTC imports need explicit, row-bound proof, never a fuzzy time window.
    legacy = entry.get('legacy_match')
    if legacy is not None:
        if (legacy != {'id': row['id'], 'recorded': recorded.isoformat()}
                or recorded != stamp + timedelta(hours=8)):
            return None
    elif recorded != stamp:
        return None
    number = str(original.get('交易订单号') or '')
    merchant = original.get('商家订单号')
    if (not re.fullmatch(r'[0-9]{32}', number) or number[:8] != stamp.strftime('%Y%m%d')
            or not isinstance(merchant, str) or not merchant.strip()
            or row.get('related_order_no') != merchant
            or row.get('transaction_type') != '账户存取'
            or row.get('remark') != '提现-实时提现'
            or row.get('reconciliation_status') != 'open'
            or row.get('reconciliation_type') not in ('pending_review', 'internal_transfer', None, '')):
        return None
    return stamp.replace(tzinfo=_CHINA).isoformat()


def repayment_corrections(tables, evidence):
    if evidence is None:
        return {}, []
    if evidence.get('schema') != 'panse.phone-repayment-evidence.v1':
        raise ValueError('invalid_phone_repayment_evidence')
    documents = evidence.get('documents', {})
    rows = evidence.get('rows', [])
    flows = {str(r['id']): r for r in tables.get('alipay_flows', [])}
    counts = Counter((r.get('account'), r.get('transaction_no')) for r in flows.values())
    corrections, gaps, seen = {}, [], set()
    for entry in rows:
        key = str(entry['flow_id'])
        if key in seen:
            raise ValueError('duplicate_phone_repayment_evidence')
        seen.add(key)
        original = entry['original']
        digest = entry.get('document_sha256', '')
        if not re.fullmatch('[a-f0-9]{64}', digest) or digest not in documents:
            raise ValueError('missing_phone_repayment_original_document')
        withdrawal = is_balance_withdrawal(original)
        if withdrawal and (not isinstance(documents[digest], dict)
                           or documents[digest].get('verified_original') is not True
                           or entry.get('account') != '主力号'):
            raise ValueError('unverified_phone_withdrawal')
        if not withdrawal and (original.get('交易分类') != '信用借还' or original.get('商品说明') != '信用卡还款'
                or original.get('收/支') != '不计收支' or original.get('收/付款方式') != '账户余额'
                or original.get('交易状态') != '还款成功'):
            raise ValueError('unsupported_phone_repayment_direction')
        amount = money_cents(original.get('金额'))
        if amount is None or amount <= 0:
            raise ValueError('invalid_phone_repayment_amount')
        row = flows.get(key)
        try:
            saved = money_cents(row.get('amount')) if row else None
            recorded = datetime.fromisoformat(str(row.get('transaction_time'))) if row else None
            if recorded and recorded.tzinfo:
                recorded = recorded.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            if withdrawal:
                timestamp = _withdrawal_time(entry, row, recorded) if row else None
                same_time = timestamp is not None
            else:
                same_time = recorded == datetime.fromisoformat(original['交易时间'])
        except (ValueError, TypeError):
            saved, same_time = None, False
        if (not row or row.get('account') != entry.get('account')
                or row.get('transaction_no') != original.get('交易订单号')
                or counts[(row.get('account'), row.get('transaction_no'))] != 1
                or saved not in (amount, -amount) or not same_time
                or row.get('balance') is not None
                or row.get('platform_order_no')
                or (not withdrawal and (row.get('related_order_no') or row.get('reconciliation_type')
                    not in ('pending_review', 'other', 'personal', 'credit_repayment', None, '')))):
            gaps.append(key)
            continue
        if withdrawal:
            corrections[key] = {'amount_cents': -amount, 'source_category': 'internal_transfer',
                'basis': 'balance_withdrawal', 'original_amount_cents': saved,
                'document_sha256': digest, 'transaction_no': original['交易订单号'],
                'transaction_time': timestamp, 'reason': '余额实时提现成功，支付宝流出，银行卡到账另核'}
            continue
        corrections[key] = {'amount_cents': -amount, 'source_category': 'credit_repayment',
            'original_amount_cents': saved, 'document_sha256': digest,
            'transaction_no': original['交易订单号'],
            'reason': '手机原账单：账户余额还信用卡，资金流出；偿还本金不重复计经营费用'}
    return corrections, gaps


def migration_facts(tables, evidence, date_evidence):
    """Verify original balance cells and migration anchors, never edit imported rows."""
    from app.services.unified_finance_source import _digest
    facts = (evidence or {}).get("migration_statement")
    incoming, dates, mirrors = {}, {}, {}
    if facts is None:
        return incoming, dates, mirrors
    if (facts.get("digest") != _digest({k:v for k,v in facts.items() if k != "digest"})
            or not re.fullmatch("[0-9a-f]{64}", facts.get("sha256", ""))):
        raise ValueError("migration_statement_digest")
    dates_doc = date_evidence or {}
    docs = {d["document_id"] for d in dates_doc.get("source_documents", [])
            if d.get("sha256")==facts["sha256"] and d.get("account")=="爱群号"}
    if not docs or dates_doc.get("rows_sha256") != _digest(dates_doc["rows"]):
        raise ValueError("migration_statement_source")
    origins = {r["flow_id"]:r for r in dates_doc["rows"] if r["source"]["document_id"] in docs}
    flows = {r["id"]:r for r in tables.get("alipay_flows", [])}
    if len(flows)!=len(tables.get("alipay_flows", [])):
        raise ValueError("migration_source_duplicate")
    by_reference = {}
    for movement in flows.values():
        if movement.get("transaction_no"):
            by_reference.setdefault(movement["transaction_no"], []).append(movement)
    for key, pos, previous_time, opening in facts["incoming"]:
        flow, original = flows.get(key,{}), origins.get(key,{})
        src = original.get("source",{})
        closing = money_cents(flow.get("balance"))
        amt = money_cents(flow.get("amount"))
        if (key in incoming or type(opening) is not int or _invalid_source_row(flow, original, src, pos)
                or closing is None or closing != money_cents(src["original_balance"])
                or not amt or amt >= 0 or closing-opening != -amt
                or original["expected_amount_cents"] != amt
                or len(previous_time)<19 or datetime.fromisoformat(previous_time)>=datetime.fromisoformat(src["original_transaction_time"])):
            raise ValueError("migration_incoming_stale")
        counterpart = by_reference.get(flow.get("related_order_no"), [])
        peer = counterpart[0] if len(counterpart)==1 else {}
        # A supplier category conflicts with an apparent internal payment.
        # Require a shared reference AND an independently classified transfer.
        paired = (flow.get("transaction_type")=="转账" and not flow.get("platform_order_no")
                  and peer.get("account") and peer["account"]!=flow["account"]
                  and peer.get("reconciliation_type")=="internal_transfer"
                  and not peer.get("platform_order_no") and money_cents(peer.get("amount"))==amt
                  and (peer.get("transaction_time") or "")[:10]==src["original_transaction_time"][:10])
        incoming[key] = dict(original_amount_cents=amt, amount_cents=closing-opening,
            peer_id=peer["id"] if paired else None,
            opening_cents=opening, closing_cents=closing, document_sha256=facts["sha256"],
            source_category="refund" if flow["reconciliation_type"]=="refund" else "internal_transfer" if paired else "pending_review",
            row=pos, previous_row=pos+1, previous_time=previous_time,
            reason="原表相邻两行的交易后余额增加，按收入方向核对资金，不增加销售")
    _documented_transfers(facts, origins, flows, by_reference, incoming, tables)
    signed = facts["signed"]
    if not signed or any(a[0]+1!=b[0] or a[4]-a[3]!=b[4] or a[1]<b[1] for a,b in zip(signed,signed[1:])):
        raise ValueError("migration_balance_chain")
    by_row = {r[0]:r for r in signed}
    by_key = {}
    for r in flows.values():
        if r.get("account")=="企业号" and r.get("balance") is not None:
            identity = ("".join(str(r.get("transaction_no") or "").split()),
                        money_cents(r.get("amount")), money_cents(r["balance"]))
            by_key.setdefault(identity,[]).append(r["id"])
    for pos, key, stamp, imported, retained in facts["migrated"]:
        _, day, number, amount, balance = by_row[pos]
        flow=flows.get(key,{})
        if (not number or key in dates or key in mirrors or len(retained)>1 or key in retained
                or sorted(by_key.get((number, amount, balance),[]))!=sorted([key,*retained])
                or flow.get("created_at")!=imported or flow.get("transaction_time")!=stamp
                or stamp[11:19]!="08:00:00" or datetime.fromisoformat(day).date().isoformat()!=day):
            raise ValueError("migration_corporate_stale")
        if retained:
            other=flows[retained[0]]
            if ("退款" not in str(other.get("transaction_type")) or "退款" not in str(flow.get("transaction_type"))
                    or other.get("created_at","")<=imported or not other.get("transaction_time")):
                raise ValueError("migration_mirror_conflict")
            mirrors[key]=retained[0]
        else:
            dates[key]=dict(row=pos, original_erp_transaction_time=stamp, transaction_time=day,
                document_sha256=facts["sha256"], scope="statement_day_only")
    return incoming, dates, mirrors



def transfer_source_digest(flow):
    """Bind both raw legs, including the old reference, without exporting account numbers."""
    from app.services.unified_finance_source import _digest
    bound = {k:flow.get(k) for k in (
        "id", "account", "transaction_no", "transaction_time", "transaction_type", "amount",
        "balance", "related_order_no", "counterparty", "remark", "platform_order_no",
        "reconciliation_status", "reconciliation_type")}
    if bound["transaction_time"]:
        value = datetime.fromisoformat(bound["transaction_time"])
        if value.tzinfo:
            bound["transaction_time"] = value.astimezone(_CHINA).isoformat()
    return _digest(bound)


def transfer_cell_digest(document_hash, source, proof):
    """Freeze the workbook cell address with the independently imported receipt row."""
    from app.services.unified_finance_source import _digest
    return _digest([document_hash, source, "G", proof["reference_row"], proof["reference"]])


def _documented_transfers(statement, origins, flows, by_reference, incoming, tables):
    """Use individually reconciled cells. Never shift a column at runtime or match by date alone."""
    reserved = {v["peer_id"] for v in incoming.values() if v.get("peer_id")}
    if not statement.get("transfer_cells"):
        return
    claimed_numbers = {r.get("alipay_flow_no") for rows in tables.values() for r in rows
                       if r.get("alipay_flow_no")}
    claimed_numbers.update(r.get("pay_no") for r in tables.get("prepay_ledgers", []))
    claimed_ids = {r.get("alipay_flow_id") for rows in tables.values() for r in rows
                   if r.get("alipay_flow_id")}
    claimed_ids.update(r.get("flow_id") for r in tables.get("supplier_bill_payments", []))
    from collections import Counter
    numbers = Counter(str(v.get("transaction_no") or "").split("_", 1)[0] for v in flows.values())
    used, cells, receipt_rows = set(), set(), set()
    for proof in statement.get("transfer_cells", []):
        key, peer_id = proof["receipt_id"], proof["payment_id"]
        flow, peer = flows.get(key, {}), flows.get(peer_id, {})
        item = origins.get(key, {})
        src = item.get("source", {})
        pos, ref_row = proof["receipt_row"], proof["reference_row"]
        tx = proof["reference"]
        amount = money_cents(flow.get("amount"))
        balance = money_cents(flow.get("balance"))
        if (type(key) is not int or type(peer_id) is not int or key in used or peer_id in reserved
                or type(pos) is not int or type(ref_row) is not int or min(pos, ref_row) < 3
                or pos in receipt_rows or ref_row in cells
                or proof.get("cell_digest") != transfer_cell_digest(statement["sha256"], src, proof)
                or proof["document_id"] != src.get("document_id")
                or _invalid_source_row(flow, item, src, pos) or flow.get("transaction_type") != "转账"
                or flow.get("reconciliation_type") != "customer_payment"
                or peer.get("account") not in ("主力号", "佳宝号")
                or peer.get("transaction_type") not in ("转账红包", "手机账单支出")
                or peer.get("reconciliation_type") != "internal_transfer"
                or peer.get("balance") is not None or peer.get("related_order_no")
                or any(v.get("platform_order_no") or v.get("reconciliation_status") != "open"
                       for v in (flow,peer))
                or not isinstance(tx, str) or not tx.isdigit() or not flow.get("transaction_no")
                or key in claimed_ids or peer_id in claimed_ids
                or tx in claimed_numbers or flow["transaction_no"] in claimed_numbers
                or numbers[tx] != 1 or numbers[flow["transaction_no"]] != 1
                or by_reference.get(tx) != [peer]
                or by_reference.get(flow["transaction_no"]) != [flow]
                or not amount or amount >= 0 or amount != money_cents(peer.get("amount"))
                or amount != item.get("expected_amount_cents") or -amount != money_cents(src.get("original_amount"))
                or balance is None or balance != money_cents(src.get("original_balance"))
                or balance != item.get("expected_balance_cents")
                or transfer_source_digest(flow) != proof["receipt_digest"]
                or transfer_source_digest(peer) != proof["payment_digest"]):
            raise ValueError("migration_transfer_cell_stale")
        if not peer.get("transaction_time") or not src.get("original_transaction_time"):
            raise ValueError("migration_transfer_cell_time")
        when = datetime.fromisoformat(src["original_transaction_time"])
        paid = datetime.fromisoformat(peer["transaction_time"])
        if paid.tzinfo is None:
            raise ValueError("migration_transfer_cell_timezone")
        paid = paid.astimezone(_CHINA).replace(tzinfo=None)
        if (when.tzinfo is not None or type(proof["elapsed_seconds"]) is not int
                or when.date() != paid.date() or when < paid or not tx.startswith(when.strftime("%Y%m%d"))
                or (when-paid).total_seconds() != proof["elapsed_seconds"]):
            raise ValueError("migration_transfer_cell_time")
        prior = incoming.get(key)
        if prior and (prior.get("peer_id") or prior["amount_cents"] != -amount):
            raise ValueError("migration_transfer_cell_conflict")
        used.add(key)
        reserved.add(peer_id)
        cells.add(ref_row)
        receipt_rows.add(pos)
        incoming[key] = {
            **(prior or {}), "row":pos, "reference_row":ref_row,
            "original_amount_cents":amount, "amount_cents":-amount,
            "document_sha256":statement["sha256"], "peer_id":peer_id,
            "source_category":"internal_transfer", "basis":"statement_transfer_credit",
            "verified_reference":tx,
            "reason":f"原账第{pos}行收款与第{ref_row}行关联单号及付款流水逐笔核实，内部本金不计销售或费用",
        }


def _invalid_source_row(flow, original, src, pos):
    return (flow.get("account")!="爱群号" or flow.get("transaction_time") or src.get("row")!=pos
            or flow.get("transaction_no")!=src.get("original_transaction_no")
            or flow.get("transaction_type")!=src.get("original_transaction_type")
            or flow.get("reconciliation_type") not in ("customer_payment","refund")
            or flow.get("transaction_type") not in ("转账","在线支付")
            or not original)


def _unused_auto_copy(row, flow, orders, links):
    """Recognize an orphaned import copy only. Never release an order compensation."""
    tx = flow.get("transaction_no")
    number = row.get("platform_order_no")
    return (row.get("status") == "auto" and row.get("payment_link_managed") is False
            and row.get("id") and row["id"] not in links
            and number and number == flow.get("related_order_no") and number not in orders
            and row.get("alipay_flow_no") == tx and row.get("reason") == flow.get("remark")
            and row.get("remark") == f"自动从支付宝流水 {tx} 生成"
            and not any(row.get(k) for k in ("second_inbound_confirmed", "refill_sku", "refill_tracking_no",
                "return_tracking_no", "taobao_backend_note", "customer_satisfaction"))
            and all(k in row and money_cents(row[k]) in (None, 0) for k in (
                "compensation_fee", "good_review_refund", "in_platform_total", "second_visit_fee",
                "return_pack_freight", "out_platform_total", "refill_freight", "wanshifu_deduction",
                "factory_compensation", "logistics_compensation"))
            and money_cents(row.get("direct_compensation")) == -money_cents(flow["amount"]))


def balance_pair_key(debit, credit, left, right, auto_id=None):
    from app.services.unified_finance_cost_policy import digest
    legs = [[transfer_source_digest(f), d["document_sha256"], d["sheet"], d["row"],
                    d["transaction_time"]] for f, d in ((debit, left), (credit, right))]
    return digest(legs if auto_id is None else [legs, "unused_auto_copy", auto_id])


def link_balance_pairs(norm):
    """Only signed migrated movements, after every other payment consumer."""
    keys = set((norm.master or {}).get("balance_pair_keys", ()))
    if not keys:
        return
    flows = norm.tables.get("alipay_flows", [])
    numbers = Counter(str(f.get("transaction_no") or "").split("_")[0] for f in flows)
    occupied = set(norm.claimed_expense_flows) | norm.budget_cash_ids
    for p in norm.n["payments"] + norm.n["period_expense_candidates"]:
        occupied.add(p.get("cash_event_id"))
        occupied.update(p.get("refund_cash_event_ids") or [])
    for p in norm.n["budgets"]:
        occupied.update(p.get("fund_cash_event_ids") or [])
        occupied.update(p.get("refund_cash_event_ids") or [])
    for p in norm.n["components"]:
        occupied.add((p.get("source_basis") or {}).get("payment_cash_id"))
    for p in norm.n["receivables"]:
        occupied.update(p.get("cash_event_ids") or [])
    used_numbers, used_ids = set(), set()
    copies, orders, linked = {}, set(), set()
    for table, rows in norm.tables.items():
        if table == "alipay_flows":
            continue
        for r in rows:
            if table in ("orders", "order_details", "order_settlements"):
                orders.update((r.get("order_no"), r.get("sub_order_no")))
            if table == "after_sales_payment_links":
                linked.add(r.get("after_sales_id"))
            if table == "after_sales" and r.get("alipay_flow_no"):
                copies.setdefault(str(r["alipay_flow_no"]).split("_")[0], []).append(r)
                continue
            for key in ("alipay_flow_no", "pay_no"):
                if r.get(key):
                    used_numbers.add(str(r[key]).split("_")[0])
            used_ids.update((r.get("alipay_flow_id"), r.get("flow_id")))
    grouped = {}
    for f in flows:
        d = norm.cash_date_overrides.get(f["id"])
        if d:
            grouped.setdefault((d["document_sha256"], d["sheet"], d["transaction_time"]), []).append((f,d))
    for rows in grouped.values():
        if len(rows) != 2:
            continue
        (a,x),(b,y) = sorted(rows, key=lambda z:z[1]["expected_amount_cents"])
        if (a["transaction_type"] != "支出" or b["transaction_type"] != "收入"
                or abs(x["row"]-y["row"]) != 1 or a["account"] != b["account"]
                or a.get("counterparty") != b.get("counterparty")
                or not re.fullmatch(r"[0-9]{14}88330", a.get("transaction_no") or "")
                or not re.fullmatch(r"[0-9]{14}88331", b.get("transaction_no") or "")
                or a.get("reconciliation_type") not in ("customer_payment","refund","refund_out")
                or b.get("reconciliation_type") not in ("customer_payment","refund_in")):
            continue
        m,n = (str(f.get("remark") or "").strip() for f in (a,b))
        refs = re.findall(r"P[0-9]{28}(?![0-9])", m)
        if not m or (m != n and (len(refs)!=1 or refs != re.findall(r"P[0-9]{28}(?![0-9])", n))):
            continue
        if any(f["id"] in used_ids or f.get("platform_order_no") or not f.get("transaction_no")
               or f["transaction_no"] in used_numbers or numbers[f["transaction_no"]] != 1 for f in (a,b)):
            continue
        ids = ["alipay:"+str(f["id"]) for f in (a,b)]
        if any(k not in norm.cash_by_id or k in occupied for k in ids):
            continue
        debit,credit = (norm.cash_by_id[k] for k in ids)
        if any(e.get("kind")!="unclassified" or e.get("direction_basis") or e.get("transfer_id")
               or e.get("principal_receipts") or e.get("principal_payment_id") or e.get("promotion_deposit")
               or e["amount_cents"] != d["expected_amount_cents"] for e,d in ((debit,x),(credit,y))):
            continue
        start,end = money_cents(b.get("balance")),money_cents(a.get("balance"))
        if (start is None or end is None or debit["amount_cents"] >= 0
                or start-end != credit["amount_cents"] or credit["amount_cents"] != -debit["amount_cents"]):
            continue
        auto_id = None
        if b["transaction_no"] in copies:
            continue
        mirror = copies.get(a["transaction_no"], [])
        if mirror:
            if (len(mirror) != 1 or a.get("reconciliation_type") not in ("refund", "refund_out")
                    or not _unused_auto_copy(mirror[0], a, orders, linked)):
                continue
            auto_id = mirror[0]["id"]
        elif a.get("reconciliation_type") != "customer_payment":
            continue
        proof = balance_pair_key(a,b,x,y,auto_id)
        if proof in keys:
            debit["balance_pair"] = dict(receipt_id=ids[1], proof=proof, rows=[x["row"],y["row"]])
            if auto_id is not None:
                debit["balance_pair"]["unused_auto_copy"] = auto_id
            credit["balance_pair_debit"] = ids[0]
            occupied.update(ids)


def _paired_phone_times(rows, bank, by_id):
    """Validate both original timestamps of a full return. No amount or category changes."""
    paired = {r["flow_id"]: r for r in rows if "refund_peer_id" in r}
    if not paired:
        return {}
    numbers = Counter(str(r.get("transaction_no") or "").split("_", 1)[0] for r in bank)
    merchants = Counter(r.get("related_order_no") for r in bank if r.get("account") == "主力号")
    signs = {}
    for key, proof in paired.items():
        other = proof["refund_peer_id"]
        if (type(other) is not int or type(key) is not int or other == key
                or paired.get(other, {}).get("refund_peer_id") != key):
            raise ValueError("phone_time_pair_missing")
        if key in signs:
            continue
        debit, credit = sorted((proof, paired[other]), key=lambda item: item["transaction_no"])
        number, refund = debit["transaction_no"], credit["transaction_no"]
        a, b = by_id.get(debit["flow_id"], {}), by_id.get(credit["flow_id"], {})
        merchant = debit["merchant_no"]
        if (not re.fullmatch(r"[0-9]{28}", number)
                or not re.fullmatch(number + r"_(?:R[0-9]{28}|[0-9]{19,41})", refund)
                or numbers[number] != 2 or not isinstance(merchant, str) or not merchant.strip()
                or merchants[merchant] != 2
                or merchant != credit["merchant_no"] or debit["document_sha256"] != credit["document_sha256"]
                or (debit["state"], debit["direction"]) != ("交易关闭", "支出")
                or (credit["state"], credit["direction"], credit["kind"]) != ("退款成功", "不计收支", "退款")
                or debit["cents"] != credit["cents"] or not a.get("counterparty")
                or a["counterparty"] != b.get("counterparty") or b.get("reconciliation_type") != "refund_in"
                or not number.startswith(datetime.fromisoformat(debit["timestamp"]).strftime("%Y%m%d"))
                or datetime.fromisoformat(credit["timestamp"]) < datetime.fromisoformat(debit["timestamp"])):
            raise ValueError("phone_time_pair_conflict")
        signs[debit["flow_id"]] = -1
        signs[credit["flow_id"]] = 1
    return signs


def phone_time_facts(tables, evidence):
    """Signed original mobile transactions with a proved legacy UTC offset.

    Refund composites require two mutually bound rows. A date change must never invent a sign or a new transaction.
    """
    rows = (evidence or {}).get('phone_time_rows', [])
    if not rows:
        return {}
    from app.services.unified_finance_hash import canonical_digest
    if (evidence.get('schema') != 'panse.phone-repayment-evidence.v1'
            or evidence.get('phone_time_digest') != canonical_digest(rows)):
        raise ValueError('phone_time_manifest')
    bank = tables.get('alipay_flows', [])
    counts = Counter(r.get('transaction_no') for r in bank if r.get('account') == '主力号')
    by_id = {r['id']: r for r in bank}
    ids = Counter(r['id'] for r in bank)
    reserved = {r['flow_id'] for r in evidence.get('rows', [])}
    paired = _paired_phone_times(rows, bank, by_id)
    dates, seen = {}, set()
    for proof in rows:
        fid, line, sha = proof['flow_id'], proof['source_line'], proof['document_sha256']
        row = by_id.get(fid, {})
        doc = evidence.get('documents', {}).get(sha) or {}
        number, source = proof['transaction_no'], proof['timestamp']
        sign = paired.get(fid)
        if sign is None:
            if (not re.fullmatch('[0-9]{20,40}', number)
                    or proof['state'] not in ('交易成功', '代付成功') or proof['direction'] not in ('收入', '支出')
                    or (proof['state'] == '代付成功' and proof['direction'] != '支出')):
                raise ValueError('phone_time_evidence_conflict')
            sign = 1 if proof['direction'] == '收入' else -1
        if (not re.fullmatch('[a-f0-9]{64}', sha) or doc.get('verified_original') is not True
                or type(fid) is not int or ids[fid] != 1 or fid in dates or fid in reserved
                or type(line) is not int or line <= 0 or (sha, line) in seen
                or row.get('account') != '主力号' or row.get('balance') is not None
                or row.get('platform_order_no') or row.get('transaction_no') != number
                or counts[number] != 1
                or (row.get('related_order_no') or '') != proof['merchant_no']
                or not proof['kind'] or row.get('transaction_type') != proof['kind']
                or type(proof['cents']) is not int or proof['cents'] <= 0
                or money_cents(row['amount']) != proof['cents'] * sign):
            raise ValueError('phone_time_evidence_conflict')
        original = datetime.fromisoformat(source)
        stored = datetime.fromisoformat(str(row['transaction_time']))
        if stored.tzinfo:
            stored = stored.astimezone(_CHINA).replace(tzinfo=None)
        if (original.tzinfo or len(source) != 19 or stored.isoformat() != proof['recorded']
                or stored != original + timedelta(hours=8)):
            raise ValueError('phone_time_offset')
        seen.add((sha, line))
        dates[fid] = dict(row=line, original_erp_transaction_time=row['transaction_time'],
            transaction_time=source[:10], original_timestamp=original.replace(tzinfo=_CHINA).isoformat(),
            document_sha256=sha, scope='verified_phone_beijing_time')
    return dates
