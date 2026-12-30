"""Sales tax period proof. Neither a cleared alert nor an outflow alone proves a tax payment."""
from collections import Counter
from datetime import timedelta, timezone
import re

from sqlalchemy import select

from app.services.unified_finance_pricing import money_cents


def period(text, day, *, confirmed=False):
    """Recognize one explicit month/quarter. Never infer last year's quarter."""
    if not day or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return None
    if any(w in text for w in ("印花", "罚", "滞纳", "所得税", "社保", "退", "预缴", "代付", "预付")):
        return None
    if not any(w in text for w in ("开票税", "无票税")) and not (confirmed and "季度税" in text):
        return None
    years = set(re.findall(r"(20\d{2})年", text))
    if len(years) > 1 or re.search(r"\d{4}(?!年)", text):
        return None
    year = next(iter(years), day[:4])
    quarters = {str("一二三四".index(x)+1) if x in "一二三四" else x
                for x in re.findall(r"第?([一二三四1234])季度", text)}
    months = {int(m) for m in re.findall(r"(\d+)月", text) if len(m) <= 2}
    if len(quarters) + len(months) != 1 or re.search(r"\d\s*[-至到、/]\s*\d", text):
        return None
    suffix = "Q" + next(iter(quarters)) if quarters else "%02d" % next(iter(months))
    key = year + "-" + suffix
    months = scope(key)
    return key if months and months[-1] <= day[:7] else None


def scope(key):
    if re.fullmatch(r"20\d\d-Q[1-4]", key):
        return [f"{key[:4]}-{i:02d}" for i in range(int(key[-1])*3-2, int(key[-1])*3+1)]
    return [key] if re.fullmatch(r"20\d\d-(0[1-9]|1[012])", key) else []


def _bound(row, alert):
    ctx = alert.context or {}
    p = ctx.get("sales_tax_wallet_v1") or {}
    phone = ctx.get("phone_statement_20261203") or {}
    user = ctx.get("sales_tax_confirmation_v1") or {}
    old = ctx.get("05_finance_20261230") or {}
    if not all(isinstance(v, dict) for v in (p, phone, user, old)) or not row.transaction_time:
        return False
    ts = row.transaction_time
    if ts.tzinfo:
        ts = ts.astimezone(timezone(timedelta(hours=8)))
    day = ts.date().isoformat()
    amount = money_cents(row.amount)
    if (alert.status != "resolved" or row.account != "主力号" or row.reconciliation_type != "tax"
            or row.reconciliation_status != "open" or row.related_order_no or row.platform_order_no
            or not row.transaction_no or not amount or amount >= 0
            or row.transaction_no != ctx.get("transaction_no") or row.transaction_no != phone.get("transaction_no")
            or not row.remark or row.remark != ctx.get("remark") or phone.get("flow_id") != row.id
            or p.get("exception_id") != alert.id or p.get("flow_id") != row.id
            or p.get("channel") != "账户余额" or p.get("paid_on") != day
            or phone.get("phone_direction") != "支出" or phone.get("phone_status") != "交易成功"
            or money_cents(phone.get("amount")) != amount or p.get("amount_cents") != -amount):
        return False
    for key, source in (("source_sha256", "source_sha256"), ("statement_digest", "row_sha256")):
        if not re.fullmatch("[a-f0-9]{64}", str(p.get(key))) or p[key] != phone.get(source):
            return False
    key = period(row.remark, day, confirmed=bool(user))
    if not key or key != p.get("period"):
        return False
    if user:
        if (user.get("kind") != "sales_tax" or user.get("confirmed_by") != "user"
                or any(user.get(k) != p[k] for k in ("exception_id","flow_id","amount_cents","statement_digest","source_sha256"))
                or key != f"{user.get('year')}-Q{user.get('quarter')}"):
            return False
    elif old.get("group") != "税款用途" or old.get("evidence") != {"flow": row.id, "value": amount}:
        return False
    return {"period": key, "amount_cents": -amount, "paid_on": day,
            "alert_id": alert.id, "row_sha256": p["statement_digest"], "source_sha256": p["source_sha256"]}


def capture(db):
    """Return only verified facts or explicit rejection. Never export alert text or payees."""
    from app.models.exception import DataException as E
    from app.models.finance import AlipayFlow as F
    from app.models.supplier_bill import SupplierBillPayment
    from app.models import Base
    from sqlalchemy import String, cast, or_, union_all
    pairs = db.execute(select(F, E).join(E, E.source_pk == cast(F.id, String)).where(
        E.source_table == "alipay_flows", E.exception_type == "finance_flow_review",
        F.reconciliation_type == "tax")).all()
    pairs = [(r, a) for r, a in pairs if isinstance(a.context, dict) and "sales_tax_wallet_v1" in a.context]
    if not pairs:
        return {}
    # Scope reference checks to these receipts, including multi-number settlements.
    numbers = {r.transaction_no for r, _ in pairs if r.transaction_no}
    ids = {r.id for r, _ in pairs}
    refs = []
    bills = set(db.scalars(select(SupplierBillPayment.flow_id).where(SupplierBillPayment.flow_id.in_(ids))))
    for table in Base.metadata.tables.values():
        if "alipay_flow_no" in table.c:
            no = table.c.alipay_flow_no
            if table.name == "factory_settlement_payments":
                refs.append(select(no).where(no.is_not(None)))
            else:
                refs.append(select(no).where(no.in_(numbers)))
        if "alipay_flow_id" in table.c:
            fk = table.c.alipay_flow_id
            bills.update(db.scalars(select(fk).where(fk.in_(ids))))
    used = {part for s in db.scalars(union_all(*refs)) for part in re.split(r"[;；,，\s]+", s) if part}
    hits = Counter(db.scalars(select(F.transaction_no).where(F.transaction_no.in_(numbers))))
    credits = db.execute(select(F.counterparty, F.remark).where(F.amount > 0,
        or_(F.counterparty.in_([r.counterparty for r, _ in pairs]),
            *(F.remark.contains(n, autoescape=True) for n in numbers)))).all()
    counts = Counter(r.id for r, _ in pairs)
    result = {}
    for r, a in pairs:
        proof = False
        if (counts[r.id] == hits[r.transaction_no] == 1 and r.transaction_no not in used and r.id not in bills
                and r.transaction_no and r.counterparty and not any(cp == r.counterparty or
                r.transaction_no in (note or "") for cp, note in credits)):
            try:
                proof = _bound(r, a)
            except (ValueError, TypeError):
                pass
        result[str(r.id)] = proof
    duplicates = Counter(v["row_sha256"] for v in result.values() if v)
    return {k: v if v and duplicates[v["row_sha256"]] == 1 else False for k, v in result.items()}
