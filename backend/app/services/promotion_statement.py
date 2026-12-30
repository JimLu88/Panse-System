"""Wanxiangtai statement evidence shared by legacy and shadow reporting."""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import re


def _stamp(row):
    """The official export key includes booking time and the original amount."""
    match = re.fullmatch(r'wxt:(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d):(\d+\.\d\d)', row.get('sync_key') or '')
    if not match:
        return None
    try:
        moment = datetime.fromisoformat(match[1])
        value = Decimal(match[2])
        if value > 0 and value == Decimal(str(row.get('amount'))):
            return moment
    except (ValueError, ArithmeticError):
        pass
    return None


def card_returns(rows, as_of):
    """Only an exact, unique internal refund can reduce the original card fee."""
    groups = defaultdict(list)
    seen = defaultdict(int)
    for r in rows:
        ref = r.get('sync_key')
        if ref:
            seen[ref] += 1
        note = r.get('remark') or ''
        for number in set(re.findall(r'订单([0-9]+)(?![0-9])', note)):
            groups[number].append(r)
    applied, unresolved = {}, set()
    for number, group in groups.items():
        refunds = [r for r in group if '退回余额' in (r.get('remark') or '')]
        if not refunds:
            continue
        unresolved.update(r['id'] for r in refunds)
        charges = [r for r in group if r.get('flow_type') == '支出'
                   and r.get('remark') == f'付款 流量金卡订单{number}余额付款']
        if len(group) != 2 or len(charges) != 1 or len(refunds) != 1:
            continue
        paid, returned = charges[0], refunds[0]
        if (returned.get('flow_type') != '退余额' or len(number) < 8
                or returned.get('remark') != f'付款退回 订单{number}退回余额'
                or paid['id'] == returned['id'] or any(r.get('alipay_flow_no') for r in group)):
            continue
        first, last = _stamp(paid), _stamp(returned)
        if not first or not last or last <= first or last.date().isoformat() > as_of:
            continue
        if any(seen[r['sync_key']] != 1 or str(r.get('transaction_date')) != t.date().isoformat()
               for r, t in ((paid, first), (returned, last))):
            continue
        gross, refund = [int(Decimal(str(r['amount'])) * 100) for r in (paid, returned)]
        if not 0 < refund <= gross:
            continue
        applied[paid['id']] = dict(payment_id=paid['id'], refund_id=returned['id'],
                                   gross_cents=gross, returned_cents=refund,
                                   returned_on=last.date().isoformat())
        unresolved.discard(returned['id'])
    return applied, unresolved


def period_values(db, start=None, end=None):
    """Legacy reports recalculate the purchase month. Refunds stay in the wallet."""
    from sqlalchemy import select
    from app.models.marketing import PromotionFlow
    from app.services.promotion_payment_evidence import recharge
    rows = db.scalars(select(PromotionFlow)).all()
    applied, _ = card_returns([vars(row) for row in rows], date.max.isoformat())
    matched = {r['refund_id'] for r in applied.values()}
    spend = defaultdict(Decimal)
    topups = Decimal(0)
    for row in rows:
        day = row.transaction_date
        if (start and (not day or day < start)) or (end and (not day or day > end)):
            continue
        if row.flow_type == '支出':
            refund = applied.get(row.id, {}).get('returned_cents', 0)
            spend[day] += row.amount - Decimal(refund) / 100
        elif recharge(row):
            topups += row.amount
        elif row.flow_type == '退余额' and row.id not in matched:
            # Preserve the legacy treatment for unrelated cashbacks only.
            if '退回余额' not in (row.remark or '') or '订单' not in row.remark:
                topups -= row.amount
    return spend, topups


def period_cost(db, start=None, end=None):
    return sum(period_values(db, start, end)[0].values(), Decimal(0))


ACCOUNT = "淘宝推广账户"
CHECK_ACCOUNT = "专户核对:万相台已记账"


def subaccount(row):
    note = row.get("remark") or ""
    return (row.get('account_name') == ACCOUNT and note.startswith("OCR自动读数")
            and "推广业务账户" in note and "万相台" in note)


def _entries(raw):
    import csv
    import io
    from datetime import timedelta
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('gb18030')
    data = [[x.strip() for x in line] for line in csv.reader(io.StringIO(text), strict=True)
            if any(x.strip() for x in line)]
    if not data or data[0][:7] != ['记账时间','交易日期','收支类型','交易类型','操作金额(元)','操作后余额(元)','备注']:
        raise ValueError("unrecognized_promotion_export")
    types = {('支出','扣款'):'支出', ('支出','付款'):'支出', ('收入','充值'):'充值', ('收入','付款退回'):'退余额'}
    entries = []
    for line in data[1:]:
        if len(line) < 7 or any(line[7:]):
            raise ValueError("ambiguous_promotion_columns")
        ts, day, direction, kind, value, after, note = line[:7]
        moment = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        lag = timedelta(days=int(kind == "扣款"))
        if (date.fromisoformat(day) + lag != moment.date()
                or not all(re.fullmatch(r"\d+\.\d\d", x) for x in (value, after)) or not Decimal(value) > 0):
            raise ValueError("promotion_booking_boundary")
        delta = int(Decimal(value)*100) * (1 if direction == "收入" else -1)
        entries.append((ts, day, types[direction,kind], kind, value, delta, int(Decimal(after)*100), note))
    if len({e[0] for e in entries}) != len(entries):
        raise ValueError("ambiguous_promotion_booking")
    return entries


def posted_scope(row):
    return subaccount(row) or (row.get('account_name') == ACCOUNT and
        (row.get('remark') or '').startswith('万相台账单记账余额 '))


def capture(files, flows, read_archive=None):
    """Freeze only hash-verified statement facts. No calculated balances or customer data."""
    import csv
    from hashlib import sha256
    from datetime import timezone, timedelta
    if read_archive is None:
        from pathlib import Path
        from app.services import import_storage
        root = (import_storage.get_root() / 'imports').resolve()
        def read_archive(path):
            target = Path(path).resolve()
            if not target.is_relative_to(root) or target.stat().st_size > 3000000:
                raise ValueError("promotion_path")
            return import_storage.read(str(target))
    original = {}
    skipped = []
    for doc in files:
        if doc.get('kind') != 'promotion':
            continue
        try:
            t = datetime.fromisoformat(str(doc['created_at']))
            if not t.tzinfo or not 0 < doc['size_bytes'] <= 3000000:
                raise ValueError("promotion_file_metadata")
            raw = read_archive(doc['stored_path'])
            if len(raw) != doc['size_bytes'] or sha256(raw).hexdigest() != doc['file_hash']:
                raise ValueError("promotion_original_mismatch")
            local = t.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
            entries = _entries(raw)
            if any(entry[0] > local for entry in entries):
                raise ValueError("promotion_future_booking")
        except (KeyError, TypeError, OSError, ValueError, csv.Error):
            skipped.append(doc['id'])
            continue
        for entry in entries:
            original.setdefault(entry, []).append((local, doc['id'], doc['file_hash']))
    by_time = defaultdict(list)
    for r in flows:
        stamp = _stamp(r)
        if stamp:
            by_time[str(stamp)].append(r)
    facts = []
    dates = set()
    counts = defaultdict(int)
    for e in original:
        counts[e[0]] += 1
    for e, docs in sorted(original.items()):
        ts, day, kind, op, amount, delta, balance, note = e
        source = by_time.get(ts, [])
        if (counts[ts] != 1 or len(source) != 1 or kind != source[0].get('flow_type')
                or str(source[0].get('transaction_date')) != day
                or source[0].get('sync_key') != f'wxt:{ts}:{amount}'
                or str(source[0].get('remark') or '').strip() != (op + ' ' + note).strip()):
            dates.add(ts[:10])
            continue
        observed, ref, digest = min(docs)
        facts.append(dict(id=source[0]['id'], ts=ts, day=day, op=op, delta=delta,
                          balance=balance, archive=ref, sha256=digest, observed=observed))
    import json
    proof = dict(entries=facts, conflicts=sorted(dates), skipped=sorted(skipped))
    proof["digest"] = sha256(json.dumps(proof,sort_keys=True).encode()).hexdigest()
    return proof


def windows(evidence, balances, flows):
    """Compare actual postings including the closing row. No OCR or estimated closing amount."""
    from datetime import timedelta
    points = {}
    for r in balances:
        d = str(r.get('as_of_date') or '')
        if r.get('account_name') == ACCOUNT and d:
            if d in points:
                return {}
            points[d] = r
    import json
    from hashlib import sha256
    if evidence and sha256(json.dumps({k:v for k,v in evidence.items() if k!="digest"},
                                      sort_keys=True).encode()).hexdigest() != evidence.get("digest"):
        raise ValueError("promotion_statement_evidence_changed")
    facts = evidence.get('entries', [])
    flow_map = {r.get("id"):r for r in flows}
    for entry in facts:
        r = flow_map.get(entry["id"], {})
        kind = {"充值":"充值","扣款":"支出","付款":"支出","付款退回":"退余额"}[entry["op"]]
        if (str(_stamp(r)) != entry["ts"] or str(r.get("transaction_date")) != entry["day"]
                or r.get("flow_type") != kind or Decimal(str(r["amount"]))*100 != abs(entry["delta"])):
            raise ValueError("promotion_statement_flow_changed")
    if not facts or not points:
        return {}
    output = {}
    for first, last in zip(sorted(points), sorted(points)[1:]):
        base_note = points[first].get("remark") or ""
        if not (posted_scope(points[first]) or (base_note.startswith("OCR自动读数")
                and "万相台" in base_note and "账户总余额" in base_note)):
            continue
        if not posted_scope(points[last]):
            continue
        if any(first <= day <= last for day in evidence.get('conflicts', [])):
            continue
        span = [e for e in facts if first <= e['ts'][:10] <= last]
        if (not span or span[0]['ts'][:10] != first or span[-1]['ts'][:10] != last
                or span[-1]['observed'][:10] != last):
            continue
        start = [e for e in span if e['ts'][:10] == first][-1]
        if start['observed'][:10] != first:
            continue
        lines = [e for e in span if e['ts'] > start['ts']]
        ids = {e['id'] for e in span}
        # A late/extra posting in ERP, including an undated or malformed key on
        # a covered business day, must not disappear behind matching endpoints.
        unexpected = False
        for r in flows:
            if r.get('id') in ids:
                continue
            stamp = _stamp(r)
            if ((stamp and first <= str(stamp.date()) <= last)
                    or (not stamp and first <= str(r.get('transaction_date')) <= last)):
                unexpected = True
                break
        if unexpected or not lines or len(ids) != len(span):
            continue
        if any(a['ts'] >= b['ts'] or a['balance'] + b['delta'] != b['balance']
               for a,b in zip(span, span[1:])):
            continue
        days = (date.fromisoformat(last) - date.fromisoformat(first)).days
        daily = [e['day'] for e in lines if e['op'] == '扣款']
        if daily != [(date.fromisoformat(first)+timedelta(days=i)).isoformat() for i in range(days)]:
            continue
        if any(not subaccount(points[d]) and posted_scope(points[d]) and
               Decimal(str(points[d]["closing_balance"])) * 100 != e["balance"]
               for d,e in ((first,start),(last,lines[-1]))):
            continue
        output[last] = dict(start=start, end=lines[-1], lines=lines)
    return output


def live_windows(db, balances):
    from sqlalchemy import select
    from app.models.marketing import PromotionFlow
    from app.models.import_file import ImportedFile
    if not any(posted_scope(vars(r)) for r in balances):
        return {}
    files = db.scalars(select(ImportedFile).where(ImportedFile.kind == "promotion")).all()
    flows = [vars(r) for r in db.scalars(select(PromotionFlow))]
    proof = capture([vars(f) for f in files], flows)
    return windows(proof, [vars(r) for r in balances], flows)


def verified_topups(tables, evidence, as_of):
    """Return only unique wallet deposits backed by both linked originals."""
    from collections import Counter
    from types import SimpleNamespace
    from app.services.promotion_payment_evidence import _key, recharge
    if not evidence:
        return {}
    flows = tables.get('promotion_flows', [])
    # Reuse the original digest, posting identity and amount checks.
    windows(evidence, [], flows)
    refs = Counter(r.get('alipay_flow_no') for r in flows)
    other = set()
    used = set()
    for name, rows in tables.items():
        if name in ('promotion_flows', 'alipay_flows'):
            continue
        for row in rows:
            other.update(re.split(r'[;；,，\s]+', str(row.get('alipay_flow_no') or '')))
            if name in ('after_sales_payment_links', 'packing_payment_allocations', 'supplier_bill_payments'):
                used.add(row.get('alipay_flow_id') or row.get('flow_id'))
    candidates = defaultdict(list)
    occurrences = Counter()
    for r in tables.get('alipay_flows', []):
        tx = str(r.get('transaction_no') or '').strip()
        occurrences[tx.split('_')[0]] += 1
        if '万相台' not in (r.get('remark') or ''):
            continue
        try:
            key = _key(SimpleNamespace(
                transaction_time=datetime.fromisoformat(str(r.get('transaction_time'))),
                amount=Decimal(str(r.get('amount'))), transaction_no=r.get('transaction_no'),
                **{k:r.get(k) for k in ('remark','transaction_type','account','counterparty',
                                         'reconciliation_status','reconciliation_type')}))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if key and key[2] == '充值':
            candidates[key[:2]].append(r)
    deposits = defaultdict(list)
    for r in flows:
        if recharge(SimpleNamespace(flow_type=r.get('flow_type'), remark=r.get('remark'))):
            deposits[str(r.get('transaction_date')), Decimal(str(r['amount']))].append(r)
    results = {}
    counts = Counter(e['id'] for e in evidence['entries'])
    for e in evidence['entries']:
        day = e['day']
        if (e['op'] != '充值' or e['delta'] <= 0 or day > as_of or counts[e['id']] != 1
                or day in evidence['conflicts'] or e['ts'][:10] != day
                or not e.get('archive') or not re.fullmatch('[0-9a-f]{64}',e.get('sha256',''))):
            continue
        amount = Decimal(e['delta']) / 100
        wallet = deposits[day, amount]
        payments = candidates[day.replace('-',''), amount]
        if len(wallet) != 1 or len(payments) != 1 or wallet[0]['id'] != e['id']:
            continue
        flow = payments[0]
        tx = flow.get('transaction_no')
        if (wallet[0].get('alipay_flow_no') != tx or occurrences[tx] != 1 or refs[tx] != 1
                or tx in other or flow.get('id') in used or flow.get('platform_order_no')
                or flow.get('account') != '主力号' or flow.get('reconciliation_type') != 'promotion'):
            continue
        results['alipay:' + str(flow['id'])] = dict(source_id=f"promotion_flows:{e['id']}",
            archive_id=e['archive'], day=day, amount_cents=e['delta'], sha256=e['sha256'])
    return results
