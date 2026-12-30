"""支付宝流水 CSV 导入。

约定列名（支付宝标准导出 + 我们的 Excel 表 9a 都用这些）：
    交易时间 / 交易流水号 / 交易类型 / 交易对象 / 交易账户 / 收支金额 /
    关联订单号 / 余额 / 核销状态 / 核销类型 / 备注
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.finance import AlipayFlow

COLUMN_MAP = {
    "交易时间": "transaction_time",
    "交易流水号": "transaction_no",
    "流水号": "transaction_no",
    "交易类型": "transaction_type",
    "交易对象": "counterparty",
    "对方账户名称": "counterparty",
    "交易账户": "counterparty_account",
    "对方账号": "counterparty_account",
    "收支金额": "amount",
    "金额": "amount",
    "关联订单号": "related_order_no",
    "商户订单号": "related_order_no",
    "余额": "balance",
    "核销状态": "reconciliation_status",
    "核销类型": "reconciliation_type",
    "备注": "remark",
}


@dataclass
class AlipayImportReport:
    inserted: int = 0
    skipped_duplicate: int = 0
    skipped_invalid: int = 0
    errors: list[str] = field(default_factory=list)
    reconciliation_ok: Optional[bool] = None
    daily_reconciliation: list[dict[str, Any]] = field(default_factory=list)


def _decimal(v: Any) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _datetime(v: Any) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def date_from_flow_no(no: Any) -> Optional[datetime]:
    """支付宝交易流水号前 8 位编码交易日期 (YYYYMMDD): 2026040722001183631429552504 → 2026-04-07。

    企业号等账户导出常缺『交易时间』列, 用流水号前缀兜底反推交易日 (设为当天 00:00)。
    仅在前 8 位是合法日期且年份在 2018~2035 时才认, 否则 None。
    """
    s = str(no or "").strip()
    if len(s) < 8 or not s[:8].isdigit():
        return None
    try:
        d = datetime.strptime(s[:8], "%Y%m%d")
    except ValueError:
        return None
    return d if 2018 <= d.year <= 2035 else None


def import_alipay_csv(db: Session, csv_text: str, *, account: str, commit: bool = True) -> AlipayImportReport:
    # 自动识别格式(同一导入口吃三种): 个人号交易记录明细 / 商家资金账单 / 标准CSV。
    head = csv_text[:2000]
    if ("支付宝交易记录明细查询" in head or ("交易号" in head and "收/支" in head)
            or "电子客户回单" in head
            or ("交易订单号" in head and "收/支" in head)):   # 回单变体(注意"交易号"不是"交易订单号"的子串)
        return import_alipay_personal_csv(db, csv_text, account=account, commit=commit)
    if "账务流水号" in head and "账户余额" in head:
        return import_alipay_bill(db, csv_text, account=account, commit=commit)

    report = AlipayImportReport()
    reader = csv.DictReader(StringIO(csv_text))
    field_map: dict[str, str] = {}
    for raw in reader.fieldnames or []:
        norm = (raw or "").strip()
        if norm in COLUMN_MAP:
            field_map[raw] = COLUMN_MAP[norm]

    if "transaction_no" not in field_map.values():
        report.errors.append("CSV 缺少『交易流水号』列")
        return report
    if "amount" not in field_map.values():
        report.errors.append("CSV 缺少『收支金额』列")
        return report

    rows: list[dict[str, Any]] = []
    for row in reader:
        payload: dict[str, Any] = {}
        for raw, fld in field_map.items():
            payload[fld] = row.get(raw)
        rows.append(payload)
    return import_alipay_rows(db, rows, account=account, report=report, commit=commit)


def import_alipay_bill(
    db: Session, text: str, *, account: str, commit: bool = True,
) -> AlipayImportReport:
    """支付宝商家『对账单』(开放平台 API / PC 下载, signcustomer 资金账单) 导入。

    格式与标准 CSV 不同 (用户 2026-06-12 反馈):
    - 头尾各有若干 `#` 注释行 (账号/起止日期/合计/导出时间);
    - 列头: 账务流水号,业务流水号,商户订单号,商品名称,发生时间,对方账号,
            收入金额(+元),支出金额(-元),账户余额(元),交易渠道,业务类型,备注;
    - 每个字段值带尾随制表符 (防 Excel 截断长数字);
    - 收入/支出分两列 → 合成带符号金额 (收入+ / 支出-)。
    """
    report = AlipayImportReport()
    # Parse records, not lines. Quoted names/remarks can contain commas and newlines.
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    rows: list[dict[str, Any]] = []
    header = None
    try:
        for cells in reader:
            cells = [c.strip().lstrip("\ufeff") for c in cells]
            if header is None:
                if not any("账务流水号" in c for c in cells) or not any("账户余额" in c for c in cells):
                    continue
                header = cells
                indices = {}
                for name in ("业务流水号", "发生时间", "收入金额", "支出金额", "账户余额", "业务类型",
                             "商品名称", "备注", "商户订单号", "对方账号"):
                    matches = [n for n, c in enumerate(header) if name in c]
                    if len(matches) > 1 or (not matches and name in
                            ("业务流水号", "发生时间", "收入金额", "支出金额", "账户余额", "业务类型")):
                        report.errors.append("支付宝账单列缺失或重复：" + name)
                        return report
                    if matches:
                        indices[name] = matches[0]
                continue
            if not any(cells) or cells[0].startswith("#"):
                continue
            def get(name):
                return cells[indices[name]] if name in indices and indices[name] < len(cells) else ""
            def money(name, *, optional=False):
                import re
                raw = get(name)
                if not raw:
                    return None if optional else Decimal("0")
                if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.][0-9]+)?", raw):
                    raise ValueError(name + "无效")
                amount = Decimal(raw.replace(",", ""))
                if abs(amount) >= Decimal("1e12") or amount != amount.quantize(Decimal("0.01")):
                    raise ValueError(name + "超出金额范围或分位精度")
                return amount
            try:
                if len(cells) <= max(indices[n] for n in ("业务流水号","发生时间","收入金额","支出金额","账户余额","业务类型")) or any(cells[len(header):]):
                    raise ValueError("账单列错位")
                if not get("业务流水号") or not get("业务类型") or not _datetime(get("发生时间")):
                    raise ValueError("缺少有效流水号、类型或交易时间")
                if not (get("收入金额") or get("支出金额")):
                    raise ValueError("收支金额均空")
                income, expense = money("收入金额"), money("支出金额")
                if income < 0 or (income and expense):
                    raise ValueError("收入为负或收支同时非零")
                balance = money("账户余额", optional=True)
            except (InvalidOperation, ValueError) as exc:
                report.skipped_invalid += 1
                report.errors.append(f"支付宝账单第{reader.line_num}行：{exc}")
                continue
            rows.append(dict(transaction_no=get("业务流水号"), transaction_time=get("发生时间"),
                transaction_type=get("业务类型"), counterparty_account=get("对方账号") or None,
                amount=income-abs(expense), related_order_no=get("商户订单号") or None,
                balance=balance, remark=" ".join(x for x in (get("商品名称"),get("备注")) if x)[:500] or None))
    except csv.Error:
        report.errors.append(f"支付宝账单第{reader.line_num}行引号或分隔符异常")
        return report
    if header is None:
        report.errors.append("非支付宝对账单格式 (未找到『账务流水号…账户余额』列头)")
        return report
    if report.errors:
        return report  # An invalid batch must not partially post.
    return import_alipay_rows(db, rows, account=account, report=report, commit=commit,
                             enterprise_bill=account == "企业号")


def _personal_existing(db, account, rows, report):
    """Personal transaction IDs survive changes of export category. Never collapse split enterprise entries."""
    seen = {}
    for row in rows:
        number = row["transaction_no"]
        if number in seen and seen[number] != row:
            report.errors.append("个人账单中同一交易号有不同记录，未导入")
            return set()
        seen[number] = row
    if not seen:
        return set()
    prior = set()
    pending = [f for f in getattr(db, 'new', ()) if isinstance(f, AlipayFlow)
               and f.account == account and f.transaction_no in seen]
    numbers = list(seen)
    with db.no_autoflush:
        for start in range(0, len(numbers), 500):
            pending.extend(db.scalars(select(AlipayFlow).where(
                AlipayFlow.account == account,
                AlipayFlow.transaction_no.in_(numbers[start:start+500]))))
    for flow in pending:
        number = flow.transaction_no
        row = seen[number]
        old = (flow.related_order_no or '').strip()
        new = (row.get("related_order_no") or '').strip()
        if (number in prior or flow.amount != row["amount"] or (old and new and old != new)):
            report.errors.append("个人账单同号多笔或金额、方向、商家单号冲突，未导入")
            return set()
        # Skipping a repeated transaction does not approve its old posting date.
        # The daily control still compares the unmodified source and ledger.
        prior.add(number)
    return prior


def import_alipay_personal_csv(
    db: Session, csv_text: str, *, account: str, commit: bool = True,
) -> AlipayImportReport:
    """支付宝【个人号】交易记录明细 CSV (consumeprod 高级查询下载, 2026-07-06 主力号)。

    结构: 前导 4 行(标题「支付宝交易记录明细查询」/账号/起止日期/分隔线) + 列头
      (交易号,商家订单号,交易创建时间,付款时间,…,类型,交易对方,商品名称,金额（元）,收/支,交易状态,…,备注,资金状态) +
      数据行 + 页脚(已收入/已支出合计/导出时间)。
    金额（元）**无符号**, 由『收/支』定正负: 支出→负 / 收入→正 / 不计收支一般保留无符号原值，已证实余额提现单列。无余额列。

    变体「电子客户回单」(2026-07-11): 主力号 App/网页导出的交易明细, 列头以「交易时间」开头
      (交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注),
      交易号列叫「交易订单号」。历史上这格式曾以无符号金额入库致 140 笔支出记成正数
      (2026-07-11 按源表整批翻负修复), 本解析器统一由『收/支』定符号, 治本。
    """
    report = AlipayImportReport()
    lines = csv_text.splitlines()
    hdr_idx = next((i for i, ln in enumerate(lines)
                    if ln.lstrip().startswith("交易号") and "收/支" in ln), None)
    if hdr_idx is None:
        # 电子客户回单变体: 列头以「交易时间」开头, 且有 收/支 + 交易订单号
        hdr_idx = next((i for i, ln in enumerate(lines)
                        if ln.lstrip().startswith("交易时间") and "收/支" in ln and "交易订单号" in ln), None)
    if hdr_idx is None:
        report.errors.append("非支付宝个人交易记录格式 (未找到『交易号…收/支』列头)")
        return report
    from app.services.unified_finance_cash_direction import is_balance_withdrawal
    records = csv.reader(StringIO("\n".join(lines[hdr_idx:])))
    header = [h.strip() for h in next(records)]
    mobile = "交易订单号" in header and "交易分类" in header

    def col(sub: str) -> Optional[int]:
        return next((i for i, h in enumerate(header) if sub in h), None)

    ci = {k: col(k) for k in ("交易号", "商家订单号", "交易创建时间", "类型",
                              "交易对方", "金额", "收/支", "备注", "商品名称")}
    # 回单变体列名兜底: 交易号列叫「交易订单号」(注意"交易号"不是它的子串, col 匹配不到)、
    # 时间列叫「交易时间」、类型列叫「交易分类」、商品列叫「商品说明」
    if ci.get("交易号") is None:
        ci["交易号"] = col("交易订单号")
    if ci.get("交易创建时间") is None:
        ci["交易创建时间"] = col("交易时间")
    if ci.get("类型") is None:
        ci["类型"] = col("交易分类")
    if ci.get("商品名称") is None:
        ci["商品名称"] = col("商品说明")
    _SKIP_PREFIXES = ("---", "已收入", "待收入", "已支出", "待支出", "导出时间", "用户:", "合计")
    rows: list[dict[str, Any]] = []
    unconfirmed_mobile = set()
    withdrawals = {}
    prior = set()
    china = timezone(timedelta(hours=8))
    for record in records:
        cells = [c.strip() for c in record]
        if not cells or not cells[0] or cells[0].startswith(_SKIP_PREFIXES):
            continue

        def g(k: str) -> Optional[str]:
            i = ci.get(k)
            return cells[i] if i is not None and i < len(cells) else None

        no = (g("交易号") or "").strip()
        if not no or not no[0].isdigit():   # 页脚/分隔行(交易号非数字)一律跳过
            continue
        mag = _decimal(g("金额")) or Decimal("0")
        direction = (g("收/支") or "").strip()
        withdrawal = mobile and is_balance_withdrawal(dict(zip(header, cells)))
        if withdrawal:
            timestamp = _datetime(g("交易创建时间"))
            if (not mag.is_finite() or mag <= 0 or mag >= Decimal("1e12") or mag % Decimal("0.01")
                    or len(header) != len(cells) or len(set(filter(None, header))) != len(list(filter(None, header)))
                    or not g("商家订单号") or not timestamp or len(g("交易创建时间")) < 19
                    or len(no) != 32 or not no.isascii() or not no.isdigit()
                    or no[:8] != timestamp.strftime("%Y%m%d")):
                report.errors.append("余额提现原件字段不完整，停止导入并核对")
                return report
            withdrawals[no] = (mag, g("商家订单号"), timestamp)
        if mobile and not withdrawal:
            original = dict(zip(header, cells))
            # Mobile exports can include card reversals and investment events
            # under 不计收支. A positive magnitude does not prove wallet income.
            if (direction not in ("收入", "支出") or original.get("交易状态") not in
                    ("交易成功", "代付成功") or not mag.is_finite() or mag <= 0
                    or mag >= Decimal("1e12") or mag % Decimal("0.01")):
                unconfirmed_mobile.add(no)
        amount = -mag if direction == "支出" or withdrawal else mag
        rows.append({
            "transaction_no": no,
            "transaction_time": g("交易创建时间"),
            "transaction_type": g("类型"),
            "counterparty": g("交易对方"),
            "amount": amount,
            "related_order_no": g("商家订单号"),
            **({"reconciliation_type": "internal_transfer"} if withdrawal else {}),
            "remark": (" ".join(x for x in (g("商品名称"), g("备注")) if x)[:500]) or None,
        })
    if withdrawals:
        # The legacy key includes the sign. Never create a second, negative copy
        # alongside an earlier unsigned import. Historical rows use the evidence layer.
        for row in rows:
            number = row['transaction_no']
            if number in withdrawals and (row.get('reconciliation_type') != 'internal_transfer'
                    or (-row['amount'], row.get('related_order_no'), _datetime(row['transaction_time'])) != withdrawals[number]):
                report.errors.append("同号提现的金额或商家单号冲突，未写入")
                return report
        existing = db.execute(select(AlipayFlow).where(AlipayFlow.account == account,
            AlipayFlow.transaction_no.in_(withdrawals))).scalars().all()
        for saved in [*existing, *getattr(db, 'new', ())]:
            if (not isinstance(saved, AlipayFlow) or saved.account != account
                    or saved.transaction_no not in withdrawals):
                continue
            mag, merchant, timestamp = withdrawals[saved.transaction_no]
            observed = saved.transaction_time
            if observed and observed.tzinfo:
                observed = observed.astimezone(china).replace(tzinfo=None)
            if (saved.transaction_no in prior or observed != timestamp
                    or saved.amount != -mag or saved.related_order_no != merchant
                    or saved.transaction_type != "账户存取"):
                report.errors.append("已存在同号异向或冲突流水，保留原记录，未重复导入提现")
                return report
            prior.add(saved.transaction_no)
        for row in rows:
            if row['transaction_no'] in withdrawals:
                row['transaction_time'] = withdrawals[row['transaction_no']][2].replace(tzinfo=china)
    if account == "主力号":
        prior.update(_personal_existing(db, account, rows, report))
        if report.errors:
            return report
        if unconfirmed_mobile - prior:
            report.errors.append(f"手机账单有{len(unconfirmed_mobile-prior)}笔新增记录需核实状态、金额或资金方向，整批未写入")
            return report
    incoming = [r for r in rows if r['transaction_no'] not in prior]
    report.skipped_duplicate += len(rows) - len(incoming)
    report = import_alipay_rows(db, incoming, account=account, report=report, commit=commit)
    if not commit:
        db.flush()
    report.daily_reconciliation = _reconcile_personal_daily(db, rows, account=account)
    report.reconciliation_ok = bool(report.daily_reconciliation) and all(
        item["ok"] for item in report.daily_reconciliation
    )
    return report


# 同一笔分账在不同支付宝导出里可能标 "分账" 或 "交易分账" — 去重时归一为同类,
# 防同一笔结算因标签不同被重复入库 (2026-06-22; 历史已清 6 条双算)。
_DEDUP_TYPE_ALIASES = {"交易分账": "分账"}


def _dedup_type(t: Optional[str]) -> str:
    s = (t or "").strip()
    return _DEDUP_TYPE_ALIASES.get(s, s)


def _reconcile_personal_daily(
    db: Session, rows: list[dict[str, Any]], *, account: str,
) -> list[dict[str, Any]]:
    """逐日核对个人支付宝源文件与 ERP：笔数、收入、支出必须全部一致。

    这是导入后的内部验收数据，不参与任何飞书推送。源文件每天滚动覆盖最近
    一个月，因此按源文件实际覆盖的首尾日期，与数据库同账户同日期全集比较。
    """
    source: dict = {}
    seen: set[tuple] = set()
    for payload in rows:
        tx_no = (payload.get("transaction_no") or "").strip()
        amount = _decimal(payload.get("amount"))
        tx_time = (
            _datetime(payload.get("transaction_time"))
            or date_from_flow_no(tx_no)
        )
        if not tx_no or amount is None or tx_time is None:
            continue
        natural_key = (
            tx_no,
            _dedup_type(payload.get("transaction_type")),
            amount,
        )
        if natural_key in seen:
            continue
        seen.add(natural_key)
        day = tx_time.date()
        stat = source.setdefault(
            day, {"count": 0, "income": Decimal("0"), "expense": Decimal("0")}
        )
        stat["count"] += 1
        if amount >= 0:
            stat["income"] += amount
        else:
            stat["expense"] += abs(amount)

    if not source:
        return []

    first_day, last_day = min(source), max(source)
    db_rows = db.execute(
        select(AlipayFlow).where(
            AlipayFlow.account == account,
            AlipayFlow.transaction_time >= datetime.combine(first_day, datetime.min.time()),
            AlipayFlow.transaction_time < datetime.combine(
                last_day + timedelta(days=1), datetime.min.time()
            ),
        )
    ).scalars().all()
    stored: dict = {}
    for row in db_rows:
        if row.transaction_time is None:
            continue
        day = row.transaction_time.date()
        stat = stored.setdefault(
            day, {"count": 0, "income": Decimal("0"), "expense": Decimal("0")}
        )
        amount = row.amount or Decimal("0")
        stat["count"] += 1
        if amount >= 0:
            stat["income"] += amount
        else:
            stat["expense"] += abs(amount)

    result = []
    day = first_day
    while day <= last_day:
        src = source.get(
            day, {"count": 0, "income": Decimal("0"), "expense": Decimal("0")}
        )
        dst = stored.get(
            day, {"count": 0, "income": Decimal("0"), "expense": Decimal("0")}
        )
        ok = (
            src["count"] == dst["count"]
            and src["income"] == dst["income"]
            and src["expense"] == dst["expense"]
        )
        result.append({
            "date": day.isoformat(),
            "source_count": src["count"],
            "source_income": str(src["income"]),
            "source_expense": str(src["expense"]),
            "erp_count": dst["count"],
            "erp_income": str(dst["income"]),
            "erp_expense": str(dst["expense"]),
            "ok": ok,
        })
        day += timedelta(days=1)
    return result


def import_alipay_rows(
    db: Session, rows: list[dict[str, Any]], *, account: str,
    report: Optional[AlipayImportReport] = None, commit: bool = True,
    enterprise_bill: bool = False,
) -> AlipayImportReport:
    """把已规范化的流水行(payload dict 列表)写入 AlipayFlow, 带去重。

    供 CSV 导入 与 截图 OCR(parse_alipay_flow_screenshot)共用。
    企业资金原件按 0057 的五列去重。无余额的旧行不能证明另一笔，
    保持旧判断。个人、标准 CSV 和 OCR 不据余额改变身份。
    """
    report = report or AlipayImportReport()
    detailed = enterprise_bill and account == "企业号"
    seen: dict[tuple, set] = {}
    if detailed:
        # Some multi-file transactions disable autoflush.
        for row in getattr(db, "new", ()):
            if isinstance(row, AlipayFlow) and row.account == account:
                key = (row.transaction_no, _dedup_type(row.transaction_type), row.amount)
                seen.setdefault(key, set()).add(row.balance)
    for payload in rows:
        tx_no = (payload.get("transaction_no") or "").strip()
        amount = _decimal(payload.get("amount"))
        if not tx_no or amount is None:
            report.skipped_invalid += 1
            continue
        tx_type = payload.get("transaction_type")
        nat_type = _dedup_type(tx_type)   # 分账/交易分账 归一, 防同笔双入
        nat_key = (tx_no, nat_type, amount)
        balance = _decimal(payload.get("balance"))
        if detailed and balance is not None and (
            not balance.is_finite() or abs(balance) >= Decimal("1e12")
            or balance != balance.quantize(Decimal("0.01"))
        ):
            report.skipped_invalid += 1
            continue
        balances = seen.setdefault(nat_key, set())
        if balances and (not detailed or balance is None or None in balances or balance in balances):
            report.skipped_duplicate += 1
            continue
        # DB 存在性: 归一类型(分账∪交易分账)匹配所有别名; 其它(含 NULL)保持原精确比对(== 处理 IS NULL)
        variants = [nat_type] + [k for k, v in _DEDUP_TYPE_ALIASES.items() if v == nat_type]
        type_cond = (AlipayFlow.transaction_type.in_(variants) if len(variants) > 1
                     else AlipayFlow.transaction_type == tx_type)
        query = select(AlipayFlow.id).where(
            AlipayFlow.account == account, AlipayFlow.transaction_no == tx_no,
            type_cond, AlipayFlow.amount == amount)
        if detailed and balance is not None:
            query = query.where((AlipayFlow.balance == balance) | AlipayFlow.balance.is_(None))
        if db.execute(query).first():
            report.skipped_duplicate += 1
            continue
        balances.add(balance)
        flow = AlipayFlow(
            account=account,
            transaction_no=tx_no,
            transaction_time=_datetime(payload.get("transaction_time")) or date_from_flow_no(tx_no),
            transaction_type=payload.get("transaction_type"),
            counterparty=payload.get("counterparty"),
            counterparty_account=payload.get("counterparty_account"),
            amount=amount,
            related_order_no=payload.get("related_order_no"),
            balance=balance,
            reconciliation_status=payload.get("reconciliation_status") or "open",
            reconciliation_type=payload.get("reconciliation_type"),
            remark=payload.get("remark"),
        )
        from app.services.customer_refund_remark import fill_order
        fill_order(flow)
        db.add(flow)
        report.inserted += 1
    if commit:
        db.commit()
    return report
