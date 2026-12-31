"""对账服务 — plan §8 的 6 条规则统一接口。

每条规则的 run_* 函数：
    - 返回 ReconciliationResult（一组 ReconciliationDiff）
    - 当差异超阈值时，往 data_exceptions 写一条 reconciliation_diff 异常
        （AI 抹平模块会读这条记录后给建议；见 plan §6.2）

阈值：
    - 货款对账（工厂）：±0.5% 或 ±5 元
    - 推广支出：±0.5% 或 ±5 元
    - 补单赔实付：单条订单 ±1 元
    - 库存资产：仅汇总数，差异由人工/AI 判断
    - 安装费/物流费：±0.5% 或 ±5 元；账单未导入时回退到售后表/订单运费
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.finance import (
    AlipayFlow, LogisticsBill, PackingBill, PackingPaymentAllocation, RefillRecord, WanshifuBill,
)
from app.models.inventory import PartInventory
from app.models.marketing import AfterSales, BrandMarketing, DailyOperation, OutsourcingExpense, PromotionFlow
from app.models.material import Material
from app.models.order import FactoryOrder, Order, PartPurchase
from app.models.prepay_ledger import PrepayLedger
from app.models.settlement import OrderSettlement
from app.services import exception_service

RuleName = Literal[
    "factory_payment",
    "install_fee",
    "promotion",
    "refill_compensation",
    "refill_transfer",
    "inventory_value",
    "logistics_fee",
    "packing_payment",
    "revenue_alipay",
    "operating_expense",
    "purchase_payment",
    "refill_commission_payout",
    "refill_express_payout",
    "aftersales_payout",
    "refund_reconciliation",
    "ledger_check",
]

DiffSeverity = Literal["ok", "warning", "error", "not_available"]


@dataclass
class ReconciliationDiff:
    """一条对账差异 / 一条对账结果。"""
    key: str                   # 业务键: 工厂名 / 订单号 / 物料编码 / ...
    expected: Optional[Decimal]  # 主表数额
    actual: Optional[Decimal]    # 校验表数额
    diff: Optional[Decimal]      # actual - expected
    severity: DiffSeverity
    message: str
    related_records: list[str] = field(default_factory=list)


@dataclass
class ReconciliationResult:
    rule: RuleName
    period_start: Optional[date]
    period_end: Optional[date]
    total_diffs: int
    ok_count: int
    warning_count: int
    error_count: int
    diffs: list[ReconciliationDiff]
    unresolved_count: int = 0   # open 异常池中本规则的未对清条数

    @property
    def verified_keys(self):
        # Per-order proof for internal review only. Keep it out of asdict/API output.
        return getattr(self, "_verified_keys", frozenset())


def _tolerance(base: Optional[Decimal], pct: Decimal, abs_floor: Decimal) -> Decimal:
    """容差 = 百分比与绝对值的较大者。base=对账基准额(账单/应收/应付); 缺省退化为绝对值。"""
    if base is None:
        return abs_floor
    try:
        return max(abs_floor, abs(Decimal(str(base))) * pct)
    except (InvalidOperation, ValueError, TypeError):
        return abs_floor


# 阈值可配 (对账建议 9): system_settings 的 recon_pct_threshold / recon_abs_floor
# 覆盖缺省 (0.5% / ¥5)。run_all 与单规则 API 入口处调 load_thresholds 刷新。
_TH = {"pct": Decimal("0.005"), "abs": Decimal("5")}


def load_thresholds(db: Session) -> None:
    try:
        from app.services import settings_service
        p = settings_service.get(db, "recon_pct_threshold", env_fallback=False)
        a = settings_service.get(db, "recon_abs_floor", env_fallback=False)
        if p:
            _TH["pct"] = Decimal(str(p))
        if a:
            _TH["abs"] = Decimal(str(a))
    except Exception:  # pragma: no cover - 配置读取失败用缺省
        pass


def _within(diff: Decimal, *, base: Optional[Decimal] = None,
            pct: Optional[Decimal] = None, abs_floor: Optional[Decimal] = None) -> bool:
    """diff 是否在容差内（取百分比与绝对值的较大者）。"""
    return abs(diff) <= _tolerance(base, pct or _TH["pct"], abs_floor or _TH["abs"])


def _classify(diff: Decimal, *, base: Optional[Decimal] = None,
              pct: Optional[Decimal] = None, abs_floor: Optional[Decimal] = None) -> DiffSeverity:
    tol = _tolerance(base, pct or _TH["pct"], abs_floor or _TH["abs"])
    if abs(diff) <= tol:
        return "ok"
    if abs(diff) <= tol * 10:
        return "warning"
    return "error"


# 工厂别名映射 (对账建议 3): system_settings.factory_aliases 存 JSON {"别名": "标准名"}。
# 货款对账里 工厂下单表名 与 支付宝对手方名 都先归一再比对。
def _factory_aliases(db: Session) -> dict[str, str]:
    try:
        import json
        from app.services import settings_service
        raw = settings_service.get(db, "factory_aliases", env_fallback=False)
        m = json.loads(raw) if raw else {}
        return {str(k).strip(): str(v).strip() for k, v in m.items()} if isinstance(m, dict) else {}
    except Exception:  # pragma: no cover
        return {}


def _canon_factory(name: Optional[str], aliases: dict[str, str]) -> str:
    n = (name or "").strip()
    return aliases.get(n, n) or "(未知工厂)"


# 财务起始线 (用户拍板 2026-06-11): 2025 年数据不再导入, 一切从 2026 年起算。
# 各规则未显式传账期时, 默认从这天开始 — 老年份的半截数据不再制造假差异。
def _finance_start(db: Session) -> date:
    try:
        from app.services import settings_service
        raw = settings_service.get(db, "finance_start_date", env_fallback=False)
        if raw:
            return date.fromisoformat(str(raw).strip())
    except Exception:  # pragma: no cover
        pass
    return date(2026, 1, 1)


def _record_exception(db, *, rule: RuleName, key: str, diff_amount: Decimal, message: str):
    """幂等写: 同 rule:key 只保留一条 open 异常，并刷新为本次扫描的真实金额。

    已被人工「做平」(status=ignored) 的也跳过 — 做平是永久豁免, cron 不会再翻出来。
    """
    from app.models.exception import DataException as _DE
    existing = db.query(_DE).filter(
        _DE.source_table == "reconciliation",
        _DE.source_pk == f"{rule}:{key}",
        _DE.exception_type == "reconciliation_diff",
        _DE.status.in_(("open", "ignored")),
    ).first()
    if existing:
        if existing.status == "open":
            # 规则/数据修正后 key 往往不变；若继续保留旧 description/context，页面会每天显示
            # 修复前的金额，造成“问题仍在复发”的假象。只刷新机器维护的 open 记录，人工做平不动。
            existing.severity = "warning" if abs(diff_amount) < Decimal("50") else "error"
            context = dict(existing.context or {})
            scan = {"rule": rule, "key": key, "diff": str(diff_amount)}
            review = context.get("reconciliation_review")
            action = "ai_smoothing_or_manual_review"
            if isinstance(review, dict):
                # A note is evidence of an earlier comparison, never a waiver.
                # Same delta with different input totals is a different comparison.
                same = review.get("scan") == {**scan, "message": message}
                detail, todo = review.get("detail"), review.get("action")
                if same and all(isinstance(v, str) and v.strip() for v in (detail, todo)):
                    message = f"{message} | 核查记录：{detail}"
                    action = todo
                    context["review_state"] = "pending_evidence"
                else:
                    action = "对账依据有变化，按本次明细复核。以前的核查记录已保留。"
                    context["review_state"] = "recheck"
            existing.description = message
            existing.suggestion_action = action
            existing.context = {**context, **scan}
        return
    exception_service.record(
        db,
        source_table="reconciliation",
        source_pk=f"{rule}:{key}",
        exception_type="reconciliation_diff",
        severity="warning" if abs(diff_amount) < Decimal("50") else "error",
        description=message,
        suggestion_action="ai_smoothing_or_manual_review",
        context={"rule": rule, "key": key, "diff": str(diff_amount)},
    )


# -------- Rule 1: 货款对账 (工厂应付 ↔ 支付宝流水) --------

def run_factory_payment(
    db: Session,
    *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """按工厂汇总 (factory_orders 应付) vs (alipay_flows 类型=factory_payment 的支出)."""
    fo_stmt = select(
        FactoryOrder.factory_name,
        func.coalesce(func.sum(FactoryOrder.factory_bill_amount), 0).label("billed"),
    ).group_by(FactoryOrder.factory_name)
    if period_start:
        fo_stmt = fo_stmt.where(FactoryOrder.order_date >= period_start)
    if period_end:
        fo_stmt = fo_stmt.where(FactoryOrder.order_date <= period_end)

    # 两侧名称都先过别名映射 (对账建议 3: "**晶"等掩码/简称对不上标准工厂名)
    aliases = _factory_aliases(db)
    # 博冠等"货款走个人账户(爱群号/主力号)、单独按月对账"的工厂, 从通用工厂货款对账排除:
    # 它们的实付在货款户里(被 #1+#2 account 角色排出 factory_payment 流水), 通用对账永远看不到→假报"实付0"。
    # 走专用月度对账(#8)。配置 system_settings['factories_separate_recon'] = ["玉山县博冠家具有限公司"] (用户 2026-06-29)。
    import json as _json_sep
    try:
        from app.services import settings_service as _ss_sep
        _sep_raw = _ss_sep.get(db, "factories_separate_recon", env_fallback=False)
        _separate_factories = {_canon_factory(str(n).strip(), aliases)
                               for n in (_json_sep.loads(_sep_raw) if _sep_raw else []) if str(n).strip()}
    except Exception:  # pragma: no cover - 配置坏不拦对账
        _separate_factories = set()
    billed_by_factory: dict[str, Decimal] = {}
    for name, billed in db.execute(fo_stmt).all():
        k = _canon_factory(name, aliases)
        billed_by_factory[k] = billed_by_factory.get(k, Decimal("0")) + Decimal(billed or 0)

    # 已登记的物料/配件供应商(木隅大板/岩板/玻璃/五金…)走【送货单对账】, 不是 FactoryOrder 成品工厂。
    # 它们的付款也标 factory_payment(供 supplier_payment_matcher 配送货单), 但【无工厂下单】→ 若进
    # 本对账会假报"应付0 实付X"。故: 对手方命中已登记供应商关键字、且该对手方无任何工厂单的, 在此排除
    # (用户 2026-06-29: 木隅工厂其实是配件采购被误当工厂对账)。
    from app.models.supplier import Supplier as _Supplier
    _sup_kws: list[str] = []
    for _sn, _kws in db.execute(
        select(_Supplier.name, _Supplier.alipay_counterparty_keywords).where(_Supplier.is_active.is_(True))
    ).all():
        _sup_kws.extend(k.strip() for k in (list(_kws or []) + [_sn]) if k and str(k).strip())

    def _is_supplier_cp(cp: Optional[str]) -> bool:
        return bool(cp) and any(kw in cp for kw in _sup_kws)

    # #1 账户角色: 货款户(爱群号/主力号)/内部户(佳宝号)= 非营收账户, 其支出走博冠按月货款专用对账(#8)
    # /送货单对账, 不是通用工厂货款。它们的脏流水(符号丢/双导)被误标 factory_payment 也在此【按账户】排除
    # → 根治"伟男(主力号)/**男(爱群号) 漏进工厂对账报假差 + 僵尸复发"(用户 2026-06-29: 博冠走李爱群+主账号)。
    from app.services import account_registry_service as _acct_reg
    _non_rev_accts = _acct_reg.non_revenue_accounts(db)

    # 流水里查 reconciliation_type = factory_payment 的支出 (amount < 0)
    # 评审财务#1: 付款侧也要按账期过滤 (与 promotion/install/logistics/revenue 一致);
    # 原来只过滤了应付侧(order_date), 付款侧取全量 → 传 period 时"当期应付 vs 历史全量实付"虚假大额差。
    flow_stmt = select(
        AlipayFlow.counterparty,
        func.coalesce(func.sum(-AlipayFlow.amount), 0).label("paid"),
    ).where(AlipayFlow.reconciliation_type == "factory_payment")
    if _non_rev_accts:
        flow_stmt = flow_stmt.where(AlipayFlow.account.notin_(_non_rev_accts))
    if period_start:
        flow_stmt = flow_stmt.where(AlipayFlow.transaction_time >= period_start)
    if period_end:
        flow_stmt = flow_stmt.where(AlipayFlow.transaction_time <= period_end)
    flow_stmt = flow_stmt.group_by(AlipayFlow.counterparty)
    paid_by_factory: dict[str, Decimal] = {}
    factory_has_nonsupplier: set[str] = set()   # 该 canon key 是否有"非供应商"对手方贡献(有则保留对账)
    for name, paid in db.execute(flow_stmt).all():
        k = _canon_factory(name, aliases) if name else "(未匹配)"
        paid_by_factory[k] = paid_by_factory.get(k, Decimal("0")) + Decimal(paid or 0)
        if not _is_supplier_cp(name):
            factory_has_nonsupplier.add(k)

    # 明细单号 (供用户去核对到底是哪几笔): 应付侧=工厂下单单号(+淘宝单号), 实付侧=支付宝流水号
    fo_detail = select(FactoryOrder.factory_name, FactoryOrder.factory_order_no,
                       FactoryOrder.platform_order_no, FactoryOrder.factory_bill_amount)
    if period_start:
        fo_detail = fo_detail.where(FactoryOrder.order_date >= period_start)
    if period_end:
        fo_detail = fo_detail.where(FactoryOrder.order_date <= period_end)
    fo_records: dict[str, list[str]] = {}
    for fname, fono, pono, amt in db.execute(fo_detail).all():
        if amt is None or Decimal(amt or 0) == 0:
            continue
        k = _canon_factory(fname, aliases)
        lab = f"工厂单 {fono or '?'}" + (f"(淘宝{pono})" if pono else "") + f" 应付¥{Decimal(amt or 0)}"
        fo_records.setdefault(k, []).append(lab)

    flow_detail = select(AlipayFlow.counterparty, AlipayFlow.transaction_no,
                         AlipayFlow.transaction_time, AlipayFlow.amount).where(
        AlipayFlow.reconciliation_type == "factory_payment")
    if _non_rev_accts:
        flow_detail = flow_detail.where(AlipayFlow.account.notin_(_non_rev_accts))
    if period_start:
        flow_detail = flow_detail.where(AlipayFlow.transaction_time >= period_start)
    if period_end:
        flow_detail = flow_detail.where(AlipayFlow.transaction_time <= period_end)
    flow_records: dict[str, list[str]] = {}
    for cp, tn, tt, amt in db.execute(flow_detail).all():
        k = _canon_factory(cp, aliases) if cp else "(未匹配)"
        d = tt.strftime("%Y-%m-%d") if tt else "无日期"
        flow_records.setdefault(k, []).append(f"支付宝流水 {tn} 实付¥{-Decimal(amt or 0)} ({d})")

    _CAP = 30  # 每侧最多列 30 条单号, 防止单元格过长; message 里给总笔数
    diffs: list[ReconciliationDiff] = []
    for factory in set(billed_by_factory) | set(paid_by_factory):
        if factory in _separate_factories:
            continue   # 博冠等走专用月度对账(#8), 不在通用工厂货款对账报(实付在货款户, 这里永远0)
        billed = billed_by_factory.get(factory, Decimal("0"))
        paid = paid_by_factory.get(factory, Decimal("0"))
        # 无工厂下单(应付0)、付款全来自已登记供应商 → 是配件/物料采购, 走送货单对账, 不在工厂货款里报假差
        if billed == 0 and factory not in factory_has_nonsupplier:
            continue
        diff = paid - billed
        sev = _classify(diff, base=billed)
        fos = fo_records.get(factory, [])
        fls = flow_records.get(factory, [])
        msg = (f"{factory}: 应付 ¥{billed}, 实付 ¥{paid}, 差 ¥{diff} "
               f"({len(fos)}笔工厂单 / {len(fls)}笔支付宝流水)")
        related = fos[:_CAP] + fls[:_CAP]
        if len(fos) > _CAP or len(fls) > _CAP:
            related.append(f"… 仅列前{_CAP}, 共 {len(fos)}工厂单/{len(fls)}流水")
        diffs.append(ReconciliationDiff(
            key=factory, expected=billed, actual=paid, diff=diff, severity=sev, message=msg,
            related_records=related,
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="factory_payment", key=factory, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("factory_payment", period_start, period_end, diffs, db)


# -------- Rule 3: 推广支出 (Phase 5 实装) --------

def run_promotion(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """推广账户充值与支付宝出账逐笔核对。充值本金与广告消耗分开。"""
    from app.services.promotion_payment_evidence import review, recharge
    from sqlalchemy import extract

    def _pf_by_month(flow_type: str) -> dict[tuple[int, int], Decimal]:
        stmt = select(
            extract("year", PromotionFlow.transaction_date).label("y"),
            extract("month", PromotionFlow.transaction_date).label("m"),
            func.coalesce(func.sum(PromotionFlow.amount), 0).label("amt"),
        ).where(PromotionFlow.flow_type == flow_type)
        if period_start:
            stmt = stmt.where(PromotionFlow.transaction_date >= period_start)
        if period_end:
            stmt = stmt.where(PromotionFlow.transaction_date <= period_end)
        stmt = stmt.group_by("y", "m")
        out: dict[tuple[int, int], Decimal] = {}
        for y, m, amt in db.execute(stmt).all():
            if y is None or m is None:
                continue
            out[(int(y), int(m))] = Decimal(amt or 0)
        return out

    from app.services.promotion_statement import period_values
    by_month_recharge = {}
    days, _ = period_values(db, period_start, period_end)
    by_month_spend = {d: v for d, v in days.items() if d}
    by_month_pf = by_month_recharge
    pf_label = "推广充值"
    by_month_af = {}
    flow_by_month = {}
    for check in review(db).values():
        r = check.row
        td = r.transaction_date
        if not recharge(r) or not td or (period_start and td < period_start) or (period_end and td > period_end):
            continue
        key = (td.year, td.month)
        by_month_recharge[key] = by_month_recharge.get(key, Decimal(0)) + r.amount
        if check.verified:
            by_month_af[key] = by_month_af.get(key, Decimal(0)) - check.candidate.amount
        flow_by_month.setdefault(key, []).append(
            f"充值 ¥{r.amount} {td} {check.reason or '已核对付款'} 流水号{r.alipay_flow_no or '(缺)'}")

    diffs: list[ReconciliationDiff] = []
    for key in sorted(set(by_month_pf) | set(by_month_af)):
        y, m = key
        expected = by_month_pf.get(key, Decimal("0"))
        actual = by_month_af.get(key, Decimal("0"))
        diff = actual - expected
        sev = _classify(diff, base=expected)
        period_key = f"{y}-{m:02d}"
        if diff and sev == "ok":
            sev = "warning"
        fls = flow_by_month.get(key, [])
        msg = f"{period_key}: {pf_label} ¥{expected}, 已核对支付宝付款 ¥{actual}, 差 ¥{diff} ({len(fls)}笔充值)"
        diffs.append(ReconciliationDiff(
            key=period_key, expected=expected, actual=actual, diff=diff,
            severity=sev, message=msg, related_records=fls[:50],
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="promotion", key=period_key, diff_amount=diff, message=msg)

    # 退款闭环: 支付宝推广类回流 (amount>0) ↔ 推广表「退款」(按月)
    by_month_refund_pf = _pf_by_month("退款")
    af_in_stmt = select(
        extract("year", AlipayFlow.transaction_time).label("y"),
        extract("month", AlipayFlow.transaction_time).label("m"),
        func.coalesce(func.sum(AlipayFlow.amount), 0).label("got"),
    ).where(AlipayFlow.reconciliation_type == "promotion", AlipayFlow.amount > 0)
    if period_start:
        af_in_stmt = af_in_stmt.where(AlipayFlow.transaction_time >= period_start)
    if period_end:
        af_in_stmt = af_in_stmt.where(AlipayFlow.transaction_time <= period_end)
    by_month_refund_af: dict[tuple[int, int], Decimal] = {
        (int(y), int(m)): Decimal(got or 0)
        for y, m, got in db.execute(af_in_stmt.group_by("y", "m")).all()
        if y is not None and m is not None
    }
    for key in sorted(set(by_month_refund_pf) | set(by_month_refund_af)):
        y, m = key
        exp_r = by_month_refund_pf.get(key, Decimal("0"))
        act_r = by_month_refund_af.get(key, Decimal("0"))
        d_r = act_r - exp_r
        sev_r = _classify(d_r, base=exp_r)
        k_r = f"{y}-{m:02d} 退款"
        msg_r = f"{y}-{m:02d} 推广退款: 推广表登记 ¥{exp_r}, 支付宝回流 ¥{act_r}, 差 ¥{d_r}"
        diffs.append(ReconciliationDiff(key=k_r, expected=exp_r, actual=act_r,
                                        diff=d_r, severity=sev_r, message=msg_r))
        if sev_r != "ok" and record_exceptions:
            _record_exception(db, rule="promotion", key=k_r, diff_amount=d_r, message=msg_r)

    # 余额勾稽提示: 累计充值 vs 累计消耗 (消耗 > 充值 = 推广账户在吃老本或数据缺)
    if by_month_recharge or by_month_spend:
        total_recharge = sum(by_month_recharge.values(), Decimal("0"))
        total_spend = sum(by_month_spend.values(), Decimal("0"))
        diffs.append(ReconciliationDiff(
            key="充值vs消耗", expected=total_recharge, actual=total_spend,
            diff=total_spend - total_recharge,
            severity="ok" if total_spend <= total_recharge else "warning",
            message=f"账期内累计充值 ¥{total_recharge}, 累计消耗 ¥{total_spend}"
                    + (" — 消耗超过充值, 请核对推广账户期初余额或补充值记录"
                       if total_spend > total_recharge else ""),
        ))

    if not diffs:
        diffs = [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None,
            severity="not_available",
            message="无推广记录数据可对账 (空表)",
        )]
    if record_exceptions:
        db.flush()
    return _result("promotion", period_start, period_end, diffs, db)


# -------- Rule 4: 补单赔实付 --------

def run_refill_compensation(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """补单成本 ↔ 关联订单实付金额差额。

    对每条 refill_record，比较 total_cost 与同 order_no 主订单 paid_amount
    （主订单可能不存在 → severity=warning）。period_start/period_end 按补单日筛。
    """
    # 一次性建订单实付映射, 避免逐行查 (N+1)
    paid_by_order: dict[str, Optional[Decimal]] = {
        order_no: paid
        for order_no, paid in db.execute(
            select(Order.order_no, Order.paid_amount).where(Order.order_no.isnot(None))
        ).all()
    }

    stmt = select(RefillRecord)
    if period_start:
        stmt = stmt.where(RefillRecord.refill_date >= period_start)
    if period_end:
        stmt = stmt.where(RefillRecord.refill_date <= period_end)
    rows = db.execute(stmt).scalars().all()

    diffs: list[ReconciliationDiff] = []
    for r in rows:
        if r.order_no not in paid_by_order:
            # 主订单不在订单总表 (老订单未导入) → 数据缺失提示, 不算差异
            # (2026-06-11: 此前 940 条这类记录把"提示"数刷到 1100+)
            diffs.append(ReconciliationDiff(
                key=r.order_no,
                expected=r.total_cost,
                actual=None,
                diff=None,
                severity="not_available",
                message=f"补单 {r.order_no}: 主订单未导入系统, 暂无法对比 (导入该期订单后自动恢复)",
            ))
            continue
        # 用户拍板公式 (2026-06-11): total_cost = 本金 + 佣金 + 快递 + 税金 + 淘宝手续费;
        # 主单实付 ≈ 本金 → 对比口径 = 实付 ↔ (total_cost − 佣金 − 快递 − 平台手续费)。
        # 税金无独立字段, 留在残差里 → 容差放宽到 2% 吸收。
        structural = (Decimal(r.commission or 0) + Decimal(r.refill_freight or 0)
                      + Decimal(r.platform_fee or 0))
        expected = (Decimal(r.total_cost or 0) - structural)
        paid_raw = paid_by_order[r.order_no]
        # 主单存在但实付为空/为 0 (历史导入缺字段) → 数据缺失, 不是真实差额,
        # 报提示而非严重 (2026-06-11: 此前 0 元假差额刷出 1300+ 条噪音)。
        if paid_raw is None or Decimal(paid_raw or 0) == 0:
            diffs.append(ReconciliationDiff(
                key=r.order_no, expected=expected, actual=None, diff=None,
                severity="not_available",
                message=f"补单 {r.order_no}: 主单缺实付金额 (待补订单数据), 暂无法对比。",
            ))
            continue
        actual = paid_raw or Decimal("0")
        diff = actual - expected
        sev = _classify(diff, base=expected, abs_floor=Decimal("1"), pct=Decimal("0.02"))
        msg = (f"补单 {r.order_no}: 本金应为 ¥{expected} (=总成本 {r.total_cost} − 佣金/快递/手续费 "
               f"{structural}), 主单实付 ¥{actual}, 差 ¥{diff} (容差含税金)")
        diffs.append(ReconciliationDiff(
            key=r.order_no, expected=expected, actual=actual, diff=diff, severity=sev, message=msg,
        ))
        if sev not in ("ok", "not_available") and record_exceptions:
            _record_exception(db, rule="refill_compensation", key=r.order_no, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("refill_compensation", period_start, period_end, diffs, db)


# -------- Rule 4 重做 (2026-06-19): 刷单对账 (补单按日汇总 ↔ 转徐晶晶 b流水/Y 两笔) --------
# 旧「补单赔实付」run_refill_compensation 假设补单是真卖货、有产品本金、实付≈本金 —— 对刷单(假单)
# 完全是错的, 只会产生假异常, 已从 RULES 摘除(保留函数)。补单 = 刷单: 钱按日批量转给中间人徐晶晶,
# 支付宝流水 remark = '{月.日}-b流水'(当日订单额汇总) / '{月.日}-Y'(当日佣金汇总), 两笔分开转。
# 本规则核对: 账上该转(补单按 refill_date 汇总) ↔ 实际转(支付宝转徐晶晶), 订单额/佣金各一条。

_REFILL_PAYEE = "%晶晶%"   # 中间人对手方 LIKE (用 LIKE 兼容掩码和 sqlite 测试)
_ALT_REFILL_PAYEES = ("俩仟万设计理念店",)
_ALT_REFILL_LOOKBACK_DAYS = 3
_CN_TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class _AlternateRefillAssignment:
    flow_id: int
    business_date: date
    kind: Literal["order_amount", "commission"]
    amount: Decimal


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _refill_expected_totals(
    db: Session,
) -> tuple[dict[date, Decimal], dict[date, Decimal], dict[date, Decimal], dict[date, Decimal]]:
    """返回全部补单与徐晶晶常规批次口径，供替代收款方精确补齐差额。"""
    from collections import defaultdict

    all_amt: dict[date, Decimal] = defaultdict(Decimal)
    all_comm: dict[date, Decimal] = defaultdict(Decimal)
    regular_amt: dict[date, Decimal] = defaultdict(Decimal)
    regular_comm: dict[date, Decimal] = defaultdict(Decimal)
    rows = db.execute(
        select(
            RefillRecord.refill_date,
            RefillRecord.order_amount,
            RefillRecord.commission,
            RefillRecord.fee_remark,
        ).where(RefillRecord.refill_date.isnot(None))
    ).all()
    for business_date, amount, commission, fee_remark in rows:
        all_amt[business_date] += Decimal(amount or 0)
        all_comm[business_date] += Decimal(commission or 0)
        if "非晶晶代付" in str(fee_remark or ""):
            continue
        regular_amt[business_date] += Decimal(amount or 0)
        regular_comm[business_date] += Decimal(commission or 0)
    return all_amt, all_comm, regular_amt, regular_comm


def _dated_refill_transfers(db: Session) -> tuple[dict[date, Decimal], dict[date, Decimal]]:
    """解析带业务日备注的徐晶晶本金/佣金转款。"""
    from collections import defaultdict

    paid_amt: dict[date, Decimal] = defaultdict(Decimal)
    paid_comm: dict[date, Decimal] = defaultdict(Decimal)
    rows = db.execute(
        select(AlipayFlow.amount, AlipayFlow.remark, AlipayFlow.transaction_time).where(
            AlipayFlow.counterparty.like(_REFILL_PAYEE), AlipayFlow.amount < 0,
        )
    ).all()
    for amount, remark, transaction_time in rows:
        match = re.match(r"^\s*(\d{1,2})\.(\d{1,2})\s*-?\s*(\S+)", remark or "")
        if not match:
            continue
        month, day, transfer_type = int(match.group(1)), int(match.group(2)), match.group(3)
        year = transaction_time.year if transaction_time else date.today().year
        if transaction_time and month > transaction_time.month + 1:
            year -= 1
        try:
            business_date = date(year, month, day)
        except ValueError:
            continue
        value = abs(Decimal(amount or 0))
        if transfer_type.startswith("Y"):
            paid_comm[business_date] += value
        elif "b" in transfer_type or "流水" in transfer_type:
            paid_amt[business_date] += value
    return paid_amt, paid_comm


def _local_payment_date(value: datetime) -> date:
    if value.tzinfo is None:
        return value.date()
    return value.astimezone(_CN_TZ).date()


def _verified_import_splits(db, groups, all_amt, all_comm, dated_amt, dated_comm):
    """Read-only audit of already classified payments with two distinct import batches.

    Reconcile cash against the payable, never infer customer receipts, change
    payment classification, or manufacture a second expense. The regular and
    remaining principal/commission pairs must independently reproduce the two
    complete import batches. No nearest-date or amount tolerance here.
    """
    from collections import Counter, defaultdict

    batches = defaultdict(lambda: defaultdict(list))
    seen_orders = Counter()
    for r in db.scalars(select(RefillRecord)):
        seen_orders[r.order_no] += 1
        if r.refill_date and r.created_at:
            batches[r.refill_date][r.created_at.replace(microsecond=0)].append(r)
    counts = Counter(db.scalars(select(AlipayFlow.transaction_no)))
    used = set(db.scalars(select(RefillRecord.alipay_flow_no).where(
        RefillRecord.alipay_flow_no.isnot(None))))
    proposals = []
    # Count all feasible pairs, even competing two-payment days. Never
    # allocate the same flow twice or close one day using competing pairs.
    for (account, counterparty, paid), flows in groups.items():
        if not account or not counterparty or len(flows) < 2:
            continue
        amounts = defaultdict(list)
        for f in flows:
            amounts[-f.amount].append(f)
        for day in all_amt:
            if day > paid or (day.year, day.month) != (paid.year, paid.month):
                continue
            base = dated_amt.get(day, 0), dated_comm.get(day, 0)
            gap = all_amt[day] - base[0], all_comm.get(day, 0) - base[1]
            if min(gap) <= 0 or not amounts.get(gap[0]) or not amounts.get(gap[1]):
                continue
            for principal in amounts[gap[0]]:
                for fee in amounts[gap[1]]:
                    if principal.id != fee.id:
                        proposals.append((day, principal, fee, len(flows)))
    days = Counter(r[0] for r in proposals)
    ids = Counter(f.id for r in proposals for f in r[1:3])
    result = []
    for day, principal, fee, size in proposals:
        if size <= 2 or days[day] != 1 or len(batches[day]) != 2:
            continue
        if any(ids[f.id] != 1 or f.reconciliation_type != "refill_transfer"
               or not f.transaction_no or counts[f.transaction_no] != 1
               or f.transaction_no in used or f.reconciliation_status != "open"
               or re.search("关闭|退回|退款|失败|撤销", (f.remark or "") + (f.transaction_type or ""))
               for f in (principal, fee)):
            continue
        parts = []
        for rows in batches[day].values():
            if any(not r.order_no or seen_orders[r.order_no] != 1 or r.alipay_flow_no
                   or r.fee_remark or not r.order_amount or r.order_amount < 0
                   or not r.commission or r.commission < 0 for r in rows):
                break
            parts.append((sum(r.order_amount for r in rows), sum(r.commission for r in rows)))
        if len(parts) != 2 or parts[0] == parts[1]:
            continue
        if set(parts) != {(dated_amt.get(day, 0), dated_comm.get(day, 0)),
                          (-principal.amount, -fee.amount)}:
            continue
        result.extend((_AlternateRefillAssignment(principal.id, day, "order_amount", -principal.amount),
                       _AlternateRefillAssignment(fee.id, day, "commission", -fee.amount)))
    return result


def _infer_alternate_refill_assignments(
    db: Session,
    all_amt: dict[date, Decimal],
    all_comm: dict[date, Decimal],
    dated_amt: dict[date, Decimal],
    dated_comm: dict[date, Decimal],
    *, include_verified_splits: bool = False,
) -> list[_AlternateRefillAssignment]:
    """保守识别无业务备注的替代收款方批次。

    同账户、同收款方、同付款日必须恰好两笔；两笔金额需与最近三日某一补单业务日
    扣除已识别徐晶晶转款后的「本金差额 + 佣金差额」唯一、精确匹配，否则不自动认领。
    人工锁定为其他分类的流水不参与。
    """
    from collections import defaultdict

    from app.services import field_change_service

    payee_filters = [
        AlipayFlow.counterparty.like(f"%{payee}%") for payee in _ALT_REFILL_PAYEES
    ]
    rows = db.execute(
        select(AlipayFlow).where(
            AlipayFlow.amount < 0,
            AlipayFlow.transaction_time.isnot(None),
            or_(*payee_filters),
        )
    ).scalars().all()
    locked = field_change_service.human_pks(
        db, table="alipay_flows", field="reconciliation_type",
    )
    groups: dict[tuple[str, str, date], list[AlipayFlow]] = defaultdict(list)
    for flow in rows:
        if str(flow.id) in locked and flow.reconciliation_type != "refill_transfer":
            continue
        if flow.reconciliation_type not in (None, "boguan_payment", "refill_transfer"):
            continue
        payment_date = _local_payment_date(flow.transaction_time)
        key = (flow.account or "", (flow.counterparty or "").strip(), payment_date)
        groups[key].append(flow)

    assignments: list[_AlternateRefillAssignment] = []
    candidate_days = sorted(set(all_amt) | set(all_comm))
    for (_account, _counterparty, payment_date), flows in groups.items():
        if len(flows) != 2:
            continue
        values = [_money(abs(Decimal(flow.amount or 0))) for flow in flows]
        matches: list[tuple[date, AlipayFlow, AlipayFlow]] = []
        for business_date in candidate_days:
            lag = (payment_date - business_date).days
            if lag < 0 or lag > _ALT_REFILL_LOOKBACK_DAYS:
                continue
            expected_amt = _money(all_amt.get(business_date, 0) - dated_amt.get(business_date, 0))
            expected_comm = _money(all_comm.get(business_date, 0) - dated_comm.get(business_date, 0))
            if expected_amt <= 0 or expected_comm <= 0:
                continue
            if values[0] == expected_amt and values[1] == expected_comm:
                matches.append((business_date, flows[0], flows[1]))
            elif values[1] == expected_amt and values[0] == expected_comm:
                matches.append((business_date, flows[1], flows[0]))
        if len(matches) != 1:
            continue
        business_date, amount_flow, commission_flow = matches[0]
        assignments.extend([
            _AlternateRefillAssignment(
                flow_id=amount_flow.id,
                business_date=business_date,
                kind="order_amount",
                amount=abs(Decimal(amount_flow.amount or 0)),
            ),
            _AlternateRefillAssignment(
                flow_id=commission_flow.id,
                business_date=business_date,
                kind="commission",
                amount=abs(Decimal(commission_flow.amount or 0)),
            ),
        ])
    if include_verified_splits:
        verified = _verified_import_splits(db, groups, all_amt, all_comm, dated_amt, dated_comm)
        occupied = {row.business_date for row in assignments}
        assignments.extend(row for row in verified if row.business_date not in occupied)
    return assignments


def reclassify_alternate_refill_transfers(db: Session) -> dict:
    """把唯一精确匹配的替代收款方批次从博冠货款纠正为补单转款。"""
    all_amt, all_comm, _, _ = _refill_expected_totals(db)
    dated_amt, dated_comm = _dated_refill_transfers(db)
    assignments = _infer_alternate_refill_assignments(
        db, all_amt, all_comm, dated_amt, dated_comm,
    )
    by_id = {row.flow_id: row for row in assignments}
    flows = db.execute(
        select(AlipayFlow).where(AlipayFlow.id.in_(by_id))
    ).scalars().all() if by_id else []
    updated = 0
    for flow in flows:
        if flow.reconciliation_type != "refill_transfer":
            flow.reconciliation_type = "refill_transfer"
            updated += 1
    db.flush()
    return {
        "matched": len(assignments),
        "updated": updated,
        "business_days": sorted({str(row.business_date) for row in assignments}),
    }


def _reviewed_settlement_days(db, expected, commissions, paid, fees, alternate_days):
    """Only reconcile an explicitly documented day shift, without changing an order.

    Both legs of every touched day must tie to unique outgoing statements.
    Source and target stay in the same calendar month. Never assign by proximity.
    """
    from collections import Counter, defaultdict

    rows = db.execute(select(RefillRecord.order_no, RefillRecord.refill_date,
        RefillRecord.order_amount, RefillRecord.commission, RefillRecord.fee_remark)).all()
    grouped = defaultdict(list)
    occurrences = Counter(r.order_no for r in rows)
    for r in rows:
        if not r.refill_date or '结算批次' not in (r.fee_remark or ''):
            continue
        m = re.fullmatch(
            r'(\d{4})-\d\d-\d\d补单(?:批次)?核查纠正：财务(?:业务日归(\d{1,2})月(\d{1,2})日结算批次：源文件'
            r'(\d{1,2})\.(\d{1,2})畔色-?\.xlsx|结算批次归(\d{1,2})月(\d{1,2})日)'
            r'，匹配(\d{1,2})\.(\d{1,2})-b流水及(\d{1,2})\.(\d{1,2})-Y；'
            r'(?:补本金(\d+(?:\.\d+)?)元，)?订单主表真实(?:日期保持|下单日)(\d{1,2})月(\d{1,2})日(?:保持不变)?。',
            r.fee_remark)
        if not m or not r.order_no or occurrences[r.order_no] != 1:
            continue
        old = r.refill_date
        try:
            target = date(int(m[1]), int(m[2] or m[6]), int(m[3] or m[7]))
        except ValueError:
            continue
        if ((old.year, old.month) != (target.year, target.month) or old == target
                or (old.month, old.day) != (int(m[13]), int(m[14]))
                or any(m[k] and (int(m[k]), int(m[k+1])) != (target.month, target.day) for k in (4,8,10))
                or not r.order_amount or r.order_amount < 0 or not r.commission or r.commission < 0
                or (m[12] and Decimal(m[12]) != r.order_amount)):
            continue
        grouped[old, target].append(r)
    if not grouped:
        return
    collisions = Counter(d for pair in grouped for d in pair)
    flows = db.execute(select(AlipayFlow.transaction_no, AlipayFlow.transaction_time, AlipayFlow.account,
                              AlipayFlow.amount, AlipayFlow.remark, AlipayFlow.counterparty,
                              AlipayFlow.reconciliation_type, AlipayFlow.reconciliation_status)).all()
    counts = Counter(r.transaction_no for r in flows)
    reverted = {str(n).partition("_")[0] for n in counts if "_" in str(n)}
    markers = defaultdict(list)
    for f in flows:
        if not f.transaction_time or not f.amount or f.amount >= 0 or "晶晶" not in (f.counterparty or ""):
            continue
        m = re.match(r"^\s*(\d{1,2})\.(\d{1,2})-(b流水|Y)(?=\s|$)", f.remark or "")
        if not m:
            continue
        try:
            day = date(_local_payment_date(f.transaction_time).year, int(m[1]), int(m[2]))
        except ValueError:
            continue
        markers[day,m[3]].append(f)

    def exact(day, tag, total):
        hits = markers[day,tag]
        if total == 0:
            return not hits
        if total < 0 or len(hits) != 1:
            return False
        f = hits[0]
        allowed = ("refill_compensation",) if tag == "b流水" else ("pending_review","refill_transfer")
        return (f.account == "主力号" and f.transaction_no and counts[f.transaction_no] == 1
                and f.transaction_no not in reverted and f.reconciliation_status == "open"
                and f.reconciliation_type in allowed and -f.amount == total
                and _local_payment_date(f.transaction_time) >= day)

    for (old, target), part in grouped.items():
        if any(d in alternate_days or collisions[d] > 1 for d in (old,target)):
            continue
        orders = db.scalars(select(Order).where(Order.order_no.in_([r.order_no for r in part]))).all()
        by_no = {o.order_no:o for o in orders}
        if len(orders) != len(part) or any(
                r.order_no not in by_no or not by_no[r.order_no].is_refill
                or by_no[r.order_no].order_date != old or by_no[r.order_no].status != "signed"
                or by_no[r.order_no].paid_amount != r.order_amount or by_no[r.order_no].refund_amount != 0
                for r in part):
            continue
        amount = sum(r.order_amount for r in part)
        commission = sum(r.commission for r in part)
        shifts = [(old, -amount, -commission), (target, amount, commission)]
        if all(expected.get(d,0)+a == paid.get(d,0) and commissions.get(d,0)+c == fees.get(d,0)
               and exact(d, "b流水", paid.get(d,0)) and exact(d, "Y", fees.get(d,0))
               for d,a,c in shifts):
            for d,a,c in shifts:
                expected[d] += a
                commissions[d] += c


def run_refill_transfer(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """刷单对账: 当日补单 Σ订单额/Σ佣金 ↔ 支付宝转徐晶晶的 b流水/Y 两笔 (按业务日逐日核)。"""
    # 1. 账上该转。常规口径排除另渠道记录；若替代收款方两笔与「全部记录 - 已识别转款」
    # 唯一精确匹配，则把该业务日恢复为全部记录口径。
    all_amt, all_comm, ref_amt, ref_comm = _refill_expected_totals(db)
    tr_amt, tr_comm = _dated_refill_transfers(db)
    alternate = _infer_alternate_refill_assignments(
        db, all_amt, all_comm, tr_amt, tr_comm, include_verified_splits=True,
    )
    alternate_days = {row.business_date for row in alternate}
    for business_date in alternate_days:
        ref_amt[business_date] = all_amt[business_date]
        ref_comm[business_date] = all_comm[business_date]
    for row in alternate:
        target = tr_amt if row.kind == "order_amount" else tr_comm
        target[row.business_date] += row.amount

    _reviewed_settlement_days(db, ref_amt, ref_comm, tr_amt, tr_comm, alternate_days)
    # 3. 逐业务日对比: 订单额一条 + 佣金一条
    diffs: list[ReconciliationDiff] = []
    for d in sorted(set(ref_amt) | set(ref_comm) | set(tr_amt) | set(tr_comm)):
        if period_start and d < period_start:
            continue
        if period_end and d > period_end:
            continue
        for label, ref, tr in (
            ("订单额", ref_amt.get(d, Decimal(0)), tr_amt.get(d, Decimal(0))),
            ("佣金", ref_comm.get(d, Decimal(0)), tr_comm.get(d, Decimal(0))),
        ):
            key = f"{d}-{label}"
            # 账上有、还没转 → 待转/流水未导, 报"暂无法对比"而非差错 (避免近期未转批量误报)
            if ref > 0 and tr == 0:
                diffs.append(ReconciliationDiff(
                    key=key, expected=ref, actual=None, diff=None, severity="not_available",
                    message=f"刷单 {d} {label}: 账上Σ¥{ref}, 尚无已识别补单转款(待转或支付宝流水未导)"))
                continue
            diff = tr - ref
            sev = _classify(diff, base=ref, abs_floor=Decimal("1"), pct=Decimal("0.01"))
            msg = f"刷单 {d} {label}: 账上Σ¥{ref} ↔ 实际补单转款¥{tr}, 差¥{diff}"
            diffs.append(ReconciliationDiff(
                key=key, expected=ref, actual=tr, diff=diff, severity=sev, message=msg))
            if sev not in ("ok", "not_available") and record_exceptions:
                _record_exception(db, rule="refill_transfer", key=key, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("refill_transfer", period_start, period_end, diffs, db)


# -------- Rule 5: 库存资产估值 --------

def run_inventory_value(db: Session, *, record_exceptions: bool = True, **_) -> ReconciliationResult:
    """库存资产 = Σ (配件可用库存 × 物料单价)。账面快照, 不受账期影响 (忽略 period)。
    成品库存先不计入（需 SKU 级总成本，留 Phase 4 末做）。
    """
    stmt = (
        select(
            PartInventory.material_code,
            func.coalesce(func.sum(PartInventory.physical_qty - func.coalesce(PartInventory.locked_qty, 0)), 0).label("avail"),
            Material.price,
            Material.name,
        )
        .join(Material, PartInventory.material_code == Material.code, isouter=True)
        .group_by(PartInventory.material_code, Material.price, Material.name)
    )
    total_value = Decimal("0")
    diffs: list[ReconciliationDiff] = []
    missing_price = 0
    for code, avail, price, name in db.execute(stmt).all():
        avail_d = Decimal(int(avail or 0))
        if price is None:
            if avail_d > 0:
                missing_price += 1
            continue
        v = (price * avail_d).quantize(Decimal("0.01"))
        total_value += v
        diffs.append(ReconciliationDiff(
            key=code, expected=v, actual=v, diff=Decimal("0"), severity="ok",
            message=f"{code} {name}: {avail_d} × ¥{price} = ¥{v}",
        ))

    part_count = len(diffs)

    # 成品库存价值 (对账建议 5): 成品现货 × 该产品定价 SKU 的平均物理成本
    from app.models.inventory import ProductInventory
    from app.models.pricing import PricingSku
    cost_rows = db.execute(
        select(PricingSku.product_code, func.avg(PricingSku.physical_cost))
        .where(PricingSku.physical_cost.isnot(None))
        .group_by(PricingSku.product_code)
    ).all()
    cost_by_product = {c: Decimal(str(v)) for c, v in cost_rows if c and v is not None}
    product_value = Decimal("0")
    missing_cost = 0
    for code, qty in db.execute(
        select(ProductInventory.product_code,
               func.coalesce(func.sum(ProductInventory.physical_qty), 0))
        .group_by(ProductInventory.product_code)
    ).all():
        q = Decimal(int(qty or 0))
        if q <= 0:
            continue
        cost = cost_by_product.get(code)
        if cost is None:
            missing_cost += 1
            continue
        v = (cost * q).quantize(Decimal("0.01"))
        product_value += v
        diffs.append(ReconciliationDiff(
            key=f"成品:{code}", expected=v, actual=v, diff=Decimal("0"), severity="ok",
            message=f"成品 {code}: {q} 件 × 物理成本均值 ¥{cost.quantize(Decimal('0.01'))} = ¥{v}",
        ))

    # 汇总条目
    grand = total_value + product_value
    diffs.append(ReconciliationDiff(
        key="TOTAL",
        expected=grand, actual=grand, diff=Decimal("0"),
        severity="ok" if (missing_price == 0 and missing_cost == 0) else "warning",
        message=(f"账面价值合计 ¥{grand} = 配件 ¥{total_value} ({part_count} 项; {missing_price} 项缺价格)"
                 f" + 成品 ¥{product_value} ({missing_cost} 个产品缺成本未计入)"),
    ))
    return _result("inventory_value", None, None, diffs, db)


# -------- Rule 2: 安装费对账 (万师傅账单 ↔ 支付宝 install 支出) --------

def _month_key(d: Optional[date]) -> Optional[str]:
    return f"{d.year}-{d.month:02d}" if d else None


def _sum_by_month(rows) -> dict[str, Decimal]:
    """rows: 可迭代的 (date, amount); 按 YYYY-MM 聚合, date 为空归入 '(无日期)'。"""
    out: dict[str, Decimal] = {}
    for d, amt in rows:
        key = _month_key(d) or "(无日期)"
        out[key] = out.get(key, Decimal("0")) + Decimal(amt or 0)
    return out


def run_install_fee(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """安装费对账: 万师傅账单 (按月) ↔ 支付宝 install 支出 (按月)。

    优先用 wanshifu_bills (导入的万师傅后台账单); 若该表为空, 回退到
    售后表 after_sales.wanshifu_deduction (万师傅扣款) 作为应付口径。
    """
    has_bills = db.execute(select(func.count(WanshifuBill.id))).scalar_one() > 0
    if has_bills:
        wb_stmt = select(WanshifuBill.bill_date, WanshifuBill.amount)
        if period_start:
            wb_stmt = wb_stmt.where(WanshifuBill.bill_date >= period_start)
        if period_end:
            wb_stmt = wb_stmt.where(WanshifuBill.bill_date <= period_end)
        billed = _sum_by_month(db.execute(wb_stmt).all())
        source = "万师傅账单"
    else:
        # 对账建议 7: 万师傅账单未导入时不再用售后表做"假对比" (回退口径大量缺数,
        # 差额没有意义), 直接提示导账单后启用。
        return _result("install_fee", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="万师傅账单未导入, 暂不对比 (到 物流→万师傅对账单 导入后自动启用)",
        )], db)
        # (旧回退口径保留备查)
        as_stmt = select(AfterSales.processed_at, AfterSales.wanshifu_deduction).where(
            AfterSales.wanshifu_deduction.isnot(None),
        )
        if period_start:
            as_stmt = as_stmt.where(AfterSales.processed_at >= period_start)
        if period_end:
            as_stmt = as_stmt.where(AfterSales.processed_at <= period_end)
        billed = _sum_by_month(db.execute(as_stmt).all())
        source = "售后表万师傅扣款 (账单未导入, 回退口径)"

    # 支付宝 install 支出 (amount<0 → 取负)
    af_stmt = select(AlipayFlow.transaction_time, -AlipayFlow.amount).where(
        AlipayFlow.reconciliation_type == "install",
    )
    if period_start:
        af_stmt = af_stmt.where(AlipayFlow.transaction_time >= period_start)
    if period_end:
        af_stmt = af_stmt.where(AlipayFlow.transaction_time <= period_end)
    paid = _sum_by_month(
        (t.date() if hasattr(t, "date") else t, a) for t, a in db.execute(af_stmt).all()
    )

    if not billed and not paid:
        return _result("install_fee", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无万师傅账单 / 售后扣款 / install 流水可对账 (空数据)",
        )], db)

    diffs: list[ReconciliationDiff] = []
    for key in sorted(set(billed) | set(paid)):
        exp = billed.get(key, Decimal("0"))
        act = paid.get(key, Decimal("0"))
        diff = act - exp
        sev = _classify(diff, base=exp)
        msg = f"{key}: 应付安装费 ¥{exp} ({source}), 支付宝实付 ¥{act}, 差 ¥{diff}"
        diffs.append(ReconciliationDiff(
            key=key, expected=exp, actual=act, diff=diff, severity=sev, message=msg,
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="install_fee", key=key, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("install_fee", period_start, period_end, diffs, db)


# -------- Rule 6: 物流费核销 (物流账单 ↔ 支付宝 logistics 支出) --------

def run_logistics_fee(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """按承运商和账期选择明细或汇总。缺原件、跨月未拆分均不作已核平。"""
    stmt = select(LogisticsBill.carrier, LogisticsBill.bill_date, LogisticsBill.freight_amount,
                  LogisticsBill.row_type).where(LogisticsBill.row_type.in_(("line", "summary")))
    if period_start:
        stmt = stmt.where(LogisticsBill.bill_date >= period_start)
    if period_end:
        stmt = stmt.where(LogisticsBill.bill_date <= period_end)
    by_carrier = {}
    incomplete = set()
    for carrier, day, amount, kind in db.execute(stmt):
        k = (carrier, _month_key(day) or "(无日期)")
        if amount is None or day is None:
            incomplete.add(k[1])
            continue
        group = by_carrier.setdefault(k, {})
        group[kind] = group.get(kind, Decimal("0")) + Decimal(amount or 0)
    if not by_carrier and not db.execute(select(LogisticsBill.id).limit(1)).first():
        return _result("logistics_fee", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="物流账单未导入, 暂不对比 (到 物流→物流账单 导入后自动启用)",
        )], db)
    billed = {}
    for (_, key), group in by_carrier.items():
        if "line" in group and "summary" in group and group["line"] != group["summary"]:
            incomplete.add(key)
        billed[key] = billed.get(key, Decimal("0")) + group.get("line", group.get("summary"))
    source = "物流公司账单"

    # 运费月份标签 (2026-07-10): 物流费常"攒几个月一起付"(实测 06-27 一天四笔"挚乐2/3/4/5月运费"),
    # 按交易月分桶会全堆到付款月、账单月全空。备注带「X月」标签的 → 记到标签月(跨年按 refill 同法推),
    # 无标签才落交易月。
    import re as _re
    af_stmt = select(AlipayFlow.id, AlipayFlow.transaction_time, -AlipayFlow.amount, AlipayFlow.remark).where(
        AlipayFlow.reconciliation_type == "logistics",
    )
    # 先取款项归属月再过滤，避免月末当天及次月付款遗漏。
    def included(day):
        if not day:
            return not period_start and not period_end
        return (not period_start or day >= period_start) and (not period_end or day <= period_end)

    pending = {}
    def _bucket_rows():
        for fid, t, a, rk in db.execute(af_stmt):
            d = t.date() if hasattr(t, "date") else t
            text = str(rk or "")
            tags = _re.findall(r"(?<!\d)(\d{1,2})\s*月", text)
            spans = _re.findall(r"(?<!\d)(\d{1,2})\s*月?\s*[.、,，/至及和到\-~～]\s*(\d{1,2})\s*月", text)
            months = {int(v) for v in tags} | {int(v) for pair in spans for v in pair}
            if d and months and all(1 <= mo <= 12 for mo in months):
                dates = {date(d.year - (mo > d.month + 1), mo, 1) for mo in months}
                if len(dates) > 1:
                    for dt in dates:
                        if included(dt):
                            pending.setdefault(_month_key(dt), []).append(f"#{fid}")
                    continue
                d = dates.pop()
            if included(d):
                yield d, a
    paid = _sum_by_month(_bucket_rows())

    if not billed and not paid and not pending and not incomplete:
        return _result("logistics_fee", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无物流账单 / 订单运费 / logistics 流水可对账 (空数据)",
        )], db)

    diffs: list[ReconciliationDiff] = []
    for key in sorted(set(billed) | set(paid) | set(pending) | incomplete):
        if key not in billed or key in pending or key in incomplete:
            refs = sorted(pending.get(key, []))
            note = "物流账单未导入，" if key not in billed else ""
            if key in incomplete:
                note = "物流账单缺字段或同承运商明细与合计不符，"
            if refs:
                note += "跨月付款" + "、".join(refs) + "待分配，"
            diffs.append(ReconciliationDiff(
                key=key, expected=None if key in incomplete else billed.get(key), actual=paid.get(key), diff=None,
                severity="not_available", related_records=refs,
                message=f"{key}: {note}已归属付款 {paid.get(key, 0)} 元，暂不计算差额",
            ))
            continue
        exp = billed[key]
        act = paid.get(key, Decimal("0"))
        diff = act - exp
        # 未结款 (用户拍板 2026-06-24): 账单已出但还没付款(无支付宝实付记录) → 不算异常,
        # 等结款后有支付宝实付流水再比对。仅 应付>0 且 实付=0 视为待结款; 实付>0 仍正常对账。
        if exp > 0 and act == 0:
            diffs.append(ReconciliationDiff(
                key=key, expected=exp, actual=act, diff=diff, severity="ok",
                message=f"{key}: 应付物流费 ¥{exp} ({source}), 尚未结款(无支付宝实付记录), 待结款后比对",
            ))
            continue
        # 部分结款 (2026-07-10, 同"未结款"口径): 账单是多承运商合计(壹米/挚乐佳吉/德邦…), 各家分开付、
        # 有的走银行卡/未导账户 → 实付<应付先当在途提示, 不报异常; 余款补齐/补导流水后自动转平。
        if exp > 0 and Decimal("0") < act < exp:
            diffs.append(ReconciliationDiff(
                key=key, expected=exp, actual=act, diff=diff, severity="ok",
                message=(f"{key}: 应付物流费 ¥{exp} ({source}), 已付 ¥{act} 差 ¥{-diff}"
                         f" — 部分结款(余款或走其他渠道/未结), 待补齐后比对"),
            ))
            continue
        sev = _classify(diff, base=exp)
        msg = f"{key}: 应付物流费 ¥{exp} ({source}), 支付宝实付 ¥{act}, 差 ¥{diff}"
        diffs.append(ReconciliationDiff(
            key=key, expected=exp, actual=act, diff=diff, severity=sev, message=msg,
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="logistics_fee", key=key, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("logistics_fee", period_start, period_end, diffs, db)


# -------- Rule 6b: 打包费月结 (人工确认明细应付 ↔ 支付流水实付) --------

def run_packing_payment(
    db: Session,
    *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """按费用账期核销打包费；付款日期不直接决定账期，跨月付款由分配表拆分。"""
    from app.services import packing_payment_service

    months = set(db.execute(
        select(PackingBill.bill_month).where(PackingBill.bill_month.isnot(None)).distinct()
    ).scalars().all())
    months.update(db.execute(
        select(PackingPaymentAllocation.bill_month).distinct()
    ).scalars().all())

    def _in_period(ym: str) -> bool:
        try:
            year, month = map(int, ym.split("-"))
            start = date(year, month, 1)
            end = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
            return not ((period_start and end < period_start) or (period_end and start > period_end))
        except (TypeError, ValueError):
            return False

    diffs: list[ReconciliationDiff] = []
    for month in sorted(m for m in months if _in_period(m)):
        summary = packing_payment_service.month_summary(db, month, include_candidates=False)
        expected = Decimal(str(summary["payable_total"]))
        actual = Decimal(str(summary["paid_total"]))
        diff = actual - expected
        status = summary["status"]
        if status == "balanced":
            severity: DiffSeverity = "ok"
            message = f"{month}: 打包费应付 ¥{expected}, 实付 ¥{actual}, 已对平"
        elif status == "pending":
            severity = "ok"
            message = (f"{month}: 打包费应付 ¥{expected}, 已付 ¥{actual}, 待付 ¥{-diff}；"
                       f"付款期限 {summary['due_date']}，当前不报异常")
        else:
            severity = "warning" if abs(diff) < Decimal("50") else "error"
            status_text = {
                "unpaid": "逾期未付", "partial": "少付", "overpaid": "多付",
                "no_bill": "有付款但无账单",
            }.get(status, "未对平")
            message = f"{month}: 打包费应付 ¥{expected}, 实付 ¥{actual}, 差 ¥{diff} ({status_text})"
        related = [
            f"支付宝流水 {p['transaction_no']} 分配 ¥{p['allocated_amount']}"
            for p in summary["payments"]
        ]
        diffs.append(ReconciliationDiff(
            key=month, expected=expected, actual=actual, diff=diff,
            severity=severity, message=message, related_records=related,
        ))
        if severity not in ("ok", "not_available") and record_exceptions:
            _record_exception(db, rule="packing_payment", key=month,
                              diff_amount=diff, message=message)

    if not diffs:
        diffs.append(ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="暂无打包费明细或已分配的打包费支付流水",
        ))
    if record_exceptions:
        db.flush()
    return _result("packing_payment", period_start, period_end, diffs, db)


# -------- Rule 7: 收入对账 (订单营收 ↔ 支付宝收入) --------

# 淘金币豁免阈值: 支付宝该单收入 > 实付 且 正差 ≤ 实付×此比例 → 判为平台淘金币补贴(不报)。
# 淘金币实测占实付 1-9%; 重复流水差≈100% 远超此阈值, 不会被误豁免 (用户拍板 2026-06-21)。
_TAOJINBI_MAX_RATIO = Decimal("0.20")

# 营收对账收入侧只认"真淘宝收款账户"(企业号 / 个体户私账)。
# 爱群号 / 佳宝号 / 主力号 = 货款/采购/对外付款 + 老板个人消费账户:
#   ① 订单号是 1570… 合成号 / 商户号 → 配不到任何真订单 (实测这三户逐单匹配收入=0);
#   ② 金额丢了收/支符号 (全存正数) → 对外付款被当成客户收入;
#   ③ 还有部分双重导入 (爱群号同一笔货款在 17011/88330 两套合成交易号各录一遍、佳宝号 17 组真同号重复)。
# 三者叠加 → 只会污染"配不到订单的收入"月度兜底 (2026-06-23 实测: (无日期)兜底 ¥92.7万 + 2026-01..04 正差
# ¥55.7万 全部来自这三户)。这三户已在总账勾稽 (_LEDGER_FLOW_EXEMPT) 按"流水不完整/不连续"豁免, 营收对账同理排除。
# 注: 排除只针对营收逐单/兜底对账, 不丢任何真实匹配收入; 这三户的现金流/资产仍按金额计 (原始数据本身
# 待支付宝原始账单清洗后再修符号去重, 用户暂无 CSV)。
_NON_REVENUE_ACCOUNTS = ("爱群号", "佳宝号", "主力号")

# 配不到订单的支付宝收入里, 这些"伪订单号"是平台结算/消费券(T200P)/退款(F-refundplatform)/资金(F-capital)/
# 商户结算(HJCAEB==)/某渠道(C-aerith), 非淘宝订单收入 → 不该进营收对账月度兜底 (用户 2026-06-29 全排;
# 实测无纯数字单号 orphan, 真缺单的订单号是纯数字、仍会被正常报出)。
_NON_TAOBAO_SETTLE_PREFIXES = ("T200P", "F-", "C-", "HJCAEB")


def _is_non_taobao_settlement(ron) -> bool:
    if not ron:
        return False
    s = str(ron).strip()
    return ("==" in s) or s.startswith(_NON_TAOBAO_SETTLE_PREFIXES)


# 担保交易结算窗口: 淘宝买家付款先进担保, 确认收货后才放款到店铺支付宝, 比下单晚 1-4 周。
# 故"下单距今 < N 天"的订单, 其支付宝回款本就还没到 —— 月度兜底里不能算它"未配到流水"
# (否则当月/上月永远冒巨额假正差, 实测 2026-06 下单 ¥44万 几乎全在担保中未放款)。
# 永久逻辑: 每次跑都按 date.today() 滚动窗口, 新月份自动不再误报。
_SETTLEMENT_WINDOW_DAYS = 45


def _verified_split_return(db, key, gross, returned, received, refunded, tx):
    """A pre-release refund must be evidenced independently of the later wallet refund."""
    import csv
    import hashlib
    import io
    import zipfile
    import openpyxl
    from app.models.exception import DataException
    from app.models.import_file import ImportedFile
    from app.services import import_storage

    if (not re.fullmatch(r'[0-9]{28}', tx or '') or not 0 < refunded < received < gross
            or gross - received != returned - refunded):
        return False
    histories = db.scalars(select(DataException).where(
        DataException.source_table == 'reconciliation', DataException.source_pk == 'revenue_alipay:' + key,
        DataException.exception_type == 'reconciliation_diff', DataException.status == 'resolved'))
    evidence = [(x.context or {}).get('split_refund_evidence') for x in histories
                if isinstance(x.context, dict) and 'split_refund_evidence' in x.context]
    if len(evidence) != 1 or not isinstance(evidence[0], dict):
        return False
    proof = evidence[0]
    if (hashlib.sha256(tx.encode()).hexdigest() != proof.get('transaction_fingerprint')
            or any(type(proof.get(k)) is not int for k in ('archive_id','alipay_archive_id','order_id','line'))):
        return False
    sale = db.get(Order, proof['order_id'])
    if (not sale or sale.order_no != key or sale.platform != '淘宝' or sale.is_refill or sale.qty != 1
            or sale.status != 'signed' or sale.refund_status != '退款成功' or not sale.customer_confirmed_date
            or sale.paid_amount != gross or sale.refund_amount != returned):
        return False
    flows = db.scalars(select(AlipayFlow).where(or_(AlipayFlow.transaction_no == tx,
        AlipayFlow.platform_order_no == key)).order_by(AlipayFlow.id)).all()
    if (len(flows) != 3 or [f.id for f in flows] != proof.get('cash_ids')
            or any(f.account != '企业号' or f.transaction_no != tx or f.platform_order_no != key for f in flows)
            or [(f.transaction_type, f.reconciliation_type) for f in flows] != [
                ('交易付款','customer_payment'), ('交易分账','platform_fee'), ('交易退款','refund')]
            or flows[0].amount != received or flows[1].amount >= 0 or flows[2].amount != -refunded):
        return False
    def document(prefix, kind):
        row = db.get(ImportedFile, proof['archive_id' if kind == 'taobao' else 'alipay_archive_id'])
        if not row or row.kind != kind or not row.file_hash or row.file_hash != proof[prefix+'sha256']:
            raise ValueError('missing archive')
        raw = import_storage.read(row.stored_path)
        if len(raw) != row.size_bytes or hashlib.sha256(raw).hexdigest() != row.file_hash:
            raise ValueError('archive changed')
        return raw

    try:
        figures = dict(gross=gross, early_refund=gross-received, receipt=received, later_refund=refunded,
                       returned=returned, net=gross-returned, fee_separate=-flows[1].amount)
        if any(Decimal(proof[k]) != v for k,v in figures.items()):
            return False
        book = openpyxl.load_workbook(io.BytesIO(document('archive_', 'taobao')),
                                      read_only=True, data_only=True, keep_links=False)
        try:
            rows = book.worksheets[0].values
            header = next(rows)
            hits = [(j,dict(zip(header,row))) for j,row in enumerate(rows,2)
                    if key in [str(x).strip() for x in row[:2]]]
        finally:
            book.close()
        if len(hits) != 1 or hits[0][0] != proof['line']:
            return False
        row = hits[0][1]
        if (any(str(row[k]).strip() != v for k,v in [('子订单编号',key),('主订单编号',key),
                ('支付单号',tx),('退款状态','退款成功'),('订单状态','交易成功'),('购买数量','1')])
                or str(row['确认收货时间'])[:10] != sale.customer_confirmed_date.isoformat()
                or str(row['订单付款时间'])[:10] != sale.order_date.isoformat()
                or Decimal(str(row['买家实付金额'])) != gross or Decimal(str(row['退款金额'])) != gross-received):
            return False
        raw = document('alipay_', 'alipay')
        try:
            statement = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            statement = raw.decode('gb18030')
        lines = [[v.strip() for v in r] for r in csv.reader(io.StringIO(statement))
                 if any(key in v or tx in v for v in r[:4])]
        if (len(lines) != 3 or not lines[0][5] or lines[0][5] != lines[2][5]
                or lines[0][2] != 'T200P'+key or not re.fullmatch(key+r'_[0-9]+',lines[2][2])
                or lines[0][4][:10] != sale.customer_confirmed_date.isoformat()
                or lines[2][4] <= lines[0][4]):
            return False
        if any(not f.transaction_time for f in flows):
            return False
        return all(r[1] == tx and r[2] == f.related_order_no and r[10] == f.transaction_type
                   and f.transaction_time.date() == date.fromisoformat(r[4][:10])
                   and Decimal(r[6]) == max(f.amount,0) and Decimal(r[7]) == min(f.amount,0)
                   for r,f in zip(lines,flows))
    except (ValueError, KeyError, InvalidOperation, TypeError, OSError, zipfile.BadZipFile,
            IndexError, StopIteration, openpyxl.utils.exceptions.InvalidFileException):
        return False


def run_revenue_alipay(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """按下单日选订单，逐单核对跨期到账和退款。无归属收入按到账日检查。"""
    # 前置: 检查 related_order_no 回填率
    total_flows = db.execute(select(func.count(AlipayFlow.id))).scalar_one() or 0
    if total_flows > 0:
        linked_flows = db.execute(
            select(func.count(AlipayFlow.id)).where(AlipayFlow.related_order_no.isnot(None))
        ).scalar_one() or 0
        link_rate = linked_flows / total_flows
        if link_rate < 0.5:
            return _result("revenue_alipay", period_start, period_end, [ReconciliationDiff(
                key="all", expected=None, actual=None, diff=None, severity="not_available",
                message=f"支付宝流水 related_order_no 回填率仅 {link_rate:.0%} (<50%), "
                        "请先在支付宝流水页面运行「重新核销」后再对账。",
            )], db)

    # ── 对账建议 1 (2026-06-11 重构): 按关联订单号逐单配对, 月汇总只做兜底 ──
    # 解决旧月度口径的天然错位: 订单按"下单月"、支付宝按"到账月", 月底单永远跨月差。
    # 补单不剔除 (用户拍板: 补单回款含税费/手续费扣除, 计入收入口径, 两侧对称)。
    # 注意: 不排 is_historical — 本库导入路径给几乎所有真实订单都打了历史标。
    from app.services.smart_matching_service import _order_key as _okey

    from collections import defaultdict
    from app.services.legacy_order_evidence import report_refunds
    from app.services.order_financials import extra_aftersales_by_order, report_terms
    from app.services.unified_finance_settlement_evidence import margin_order_id

    refunds = report_refunds(db)
    after = extra_aftersales_by_order(db) if refunds else {}
    zero = Decimal("0")
    from app.services.data_quality_service import _payment_check_due
    today = date.today()
    awaiting_release = {}
    order_paid, order_month, order_date_by_key, order_status_by_key = {}, {}, {}, {}
    gross, returned = defaultdict(Decimal), defaultdict(Decimal)
    unresolved = set()
    outside = set()
    # 账期只限制订单，不截断该单在其他月份的放款或退款。
    for o in db.execute(select(
        Order.order_no, Order.order_date, Order.paid_amount, Order.buyer_payable_amount,
        Order.refund_amount, Order.buyer_freight, Order.status, Order.is_refill,
        Order.customer_confirmed_date, Order.platform,
    ).where(Order.status.notin_(["cancelled", "pending_payment"]), Order.order_date.isnot(None))):
        k = _okey(o.order_no)
        if not k:
            continue
        d = o.order_date
        if (period_start and d < period_start) or (period_end and d > period_end):
            outside.add(k)
            continue
        if k in order_paid or k != o.order_no or o.paid_amount is None:
            unresolved.add(k)
        base = o.paid_amount if o.paid_amount is not None else (
            Decimal(o.buyer_payable_amount or 0) + Decimal(o.buyer_freight or 0))
        refund, _ = report_terms(o, refunds, after.get(o.order_no, zero))
        gross[k] += base
        returned[k] += refund
        order_paid[k] = gross[k] - returned[k]
        order_month[k] = _month_key(d)
        order_date_by_key[k] = d
        order_status_by_key[k] = o.status
        if o.platform == "淘宝" and o.customer_confirmed_date:
            awaiting_release[k] = not _payment_check_due(o, today=today)

    af_stmt = select(
        AlipayFlow.transaction_time, AlipayFlow.amount, AlipayFlow.related_order_no,
        AlipayFlow.transaction_no, AlipayFlow.transaction_type, AlipayFlow.reconciliation_type,
        AlipayFlow.platform_order_no, AlipayFlow.remark, AlipayFlow.account,
    ).where(AlipayFlow.amount != 0, AlipayFlow.related_order_no.isnot(None),
            AlipayFlow.related_order_no != "", AlipayFlow.account.notin_(_NON_REVENUE_ACCOUNTS))
    reversals = defaultdict(Decimal)
    actual_refund = defaultdict(Decimal)
    signed_receipts = defaultdict(Decimal)
    agg_orders = set()
    refund_refs = set()
    from app.models.order import OrderDetail
    child_owners = defaultdict(set)
    for sub, parent in db.execute(select(OrderDetail.sub_order_no, OrderDetail.order_no).where(
            OrderDetail.sub_order_no.isnot(None), OrderDetail.sub_order_no != OrderDetail.order_no)):
        if sub and parent:
            child_owners[sub].add(parent)
    disallowed_gross = set()
    proof_receipts = defaultdict(list)
    full_returns = defaultdict(list)
    # A T200P seller transfer can mirror a receipt in the previous storefront.
    transfers = set()
    crossed = defaultdict(Decimal)
    private_refunds = {}
    enterprise_refunds = {}
    blocked_refunds = set()
    flow_income: dict[str, Decimal] = {}        # 订单键 → 收入合计
    flow_nos_by_order: dict[str, list[str]] = {}      # 订单键 → 支付宝流水号(供核对)
    flow_txns_by_order: dict[str, list] = {}          # 订单键 → 交易流水号(查同号重复入库用)
    orphan_income_by_month: dict[str, Decimal] = {}   # 配不到订单的收入按月兜底
    orphan_flow_nos_by_month: dict[str, list[str]] = {}
    # 同一交易号下可能有 ①交易付款(真实收款) ②分账/交易分账(同一笔钱的结算镜像)。收入 = 该号下
    # 真实付款之和 —— 分账不重复计(否则虚高 2 倍, 2026-06-22);而定金+尾款即便共用同一交易号也都是
    # 真实付款, 各自相加(2026-06-29 修 5117408 定金+尾款共号被『取最大』误并少算 ¥2706)。
    # 真实付款按金额去重(同号同额多条=重复入库, 只算一次), 不同额(定金≠尾款)都保留。
    # 若某交易号下只有分账没有付款 → 回退取最大(保旧口径不丢收入)。
    _txn_pay: dict[str, dict] = {}                     # 订单键 → {交易号: {真实付款金额集合}}
    _txn_all: dict[str, dict] = {}                     # 订单键 → {交易号: 该号见过的最大额(回退用)}
    for row in db.execute(af_stmt):
        t, amt, ron, tn, tt, cat, platform_no, note, account = row
        if platform_no and (("消费券" in (note or "")) or
                            (tt not in ("交易付款", "交易退款") and cat != "platform_fee")):
            disallowed_gross.add(platform_no)
        if cat in ("internal_transfer", "platform_fee", "platform_deposit"):
            if tt == "交易付款" and platform_no:
                unresolved.add(platform_no)
            continue
        if "分账" in (tt or "") and "消费券" in (note or ""):
            continue
        ref = re.sub(r"\s+", "", ron)
        exact = re.fullmatch(r"(?:T200P)?(\d{12,})(?:_(\d+))?", ref)
        k = exact[1] if exact else _okey(ron)
        amt_d = Decimal(amt)
        if amt_d < 0:
            # On a transferred shop the old account stores a full composite
            # payment*order_refund reference. Match the entire reference, not
            # just the order suffix, amount, or refund day.
            if (account == "个体户私账" and tt == "退款" and exact and exact[2]
                    and platform_no == k and cat in ("refund", "refund_out") and k in order_paid):
                original, _, detail = (tn or "").partition("*")
                ident = (k, original, ref)
                if (detail != ref or not re.fullmatch(r"[0-9]{28}", original)
                        or not re.fullmatch(r"[0-9]{15,22}_[0-9]{15,22}", ref)
                        or ident in private_refunds):
                    unresolved.add(k)
                    blocked_refunds.add(k)
                else:
                    private_refunds[ident] = -amt_d
                continue
            if tt in ("交易退款", "退款（交易 退款）") and cat not in (None, "", "refund", "refund_out"):
                unresolved.add(k)
                continue
            if exact and exact[2] and k not in order_paid and tt == "交易退款":
                refs = set(re.findall(r"T200P([0-9]{15,22})(?![0-9])", note or ""))
                if (tn and len(refs) == 1 and child_owners[k] == refs and
                        "售后退款-" + tn + "-T200P" in (note or "")
                        and cat in ("refund", "refund_out")):
                    k = next(iter(refs))
                else:
                    unresolved.update(child_owners[k] | refs)
                    continue
            if k not in order_paid or not (tt in ("交易退款", "退款（交易 退款）") or
                                           tt == "其它" and cat in ("refund", "refund_out")):
                continue
            if (not exact or not tn or (platform_no and platform_no != k)
                    or account not in ("企业号", "支付宝-企业账号")
                    or (tt == "其它" and margin_order_id(row._mapping) != k)):
                unresolved.add(k)
                continue
            ident = (k, tn, ref, amt_d)
            if ident in refund_refs:
                unresolved.add(k)
                continue
            refund_refs.add(ident)
            reversals[k, tn, account] -= amt_d
            if account == "企业号" and exact[2] and platform_no == k and tt == "交易退款":
                enterprise_refunds[k, tn, ref] = -amt_d
            if platform_no == k and tt == "交易退款" and cat == "refund":
                full_returns[k].append((tn, -amt_d))
            continue
        if cat == "refund_in" and not (tt == "交易付款" and exact and k in order_paid):
            continue
        if k and k in order_paid:
            if (not exact or not tn or (platform_no and platform_no != k)
                    or cat in ("internal_transfer", "platform_fee", "platform_deposit")):
                unresolved.add(k)
            if "店铺过户" in (note or "") and "分账" in (tt or ""):
                if (account == "企业号" and platform_no == k and ref == "T200P" + k
                        and tn and k in (note or "")):
                    transfers.add((k, tn))
                else:
                    unresolved.add(k)
                continue
            if tt == "交易付款" and exact and tn and not exact[2]:
                signed_receipts[k, tn, account] += amt_d
                if account == "企业号" and platform_no == k and cat == "customer_payment":
                    proof_receipts[k].append((tn, amt_d, t))
            elif (tt == "收入" and cat == "customer_payment" and account == "个体户私账"
                  and ref == "T200P" + k and platform_no == k and tn):
                crossed[k, tn] += amt_d
            elif "分账" not in (tt or ""):
                unresolved.add(k)
            _all = _txn_all.setdefault(k, {})
            if tn not in _all or amt_d > _all[tn]:
                _all[tn] = amt_d
            if "分账" not in (tt or ""):                # 非分账 = 真实付款(交易付款/在线支付…)
                _txn_pay.setdefault(k, {}).setdefault(tn, set()).add(amt_d)
            flow_nos_by_order.setdefault(k, []).append(f"支付宝流水 {tn} ¥{amt_d}")
            flow_txns_by_order.setdefault(k, []).append((tn, amt_d))  # 存(交易号,金额)对: 真重复=同号同额
        else:
            if k in outside:
                continue
            day = t.astimezone(ZoneInfo("Asia/Shanghai")).date() if t and t.tzinfo else (t.date() if t else None)
            if (period_start and (not day or day < period_start)) or (period_end and (not day or day > period_end)):
                continue
            if _is_non_taobao_settlement(ron):
                continue   # 伪订单号=平台结算/消费券/退款/商户结算, 非淘宝订单收入 → 不计兜底 (用户 2026-06-29 全排)
            mk = _month_key(day) or "(无日期)"
            orphan_income_by_month[mk] = orphan_income_by_month.get(mk, Decimal("0")) + amt_d
            orphan_flow_nos_by_month.setdefault(mk, []).append(f"支付宝流水 {tn} ¥{amt_d} (订单{ron})")
    for _k, _all in _txn_all.items():
        _pay = _txn_pay.get(_k, {})
        total = Decimal("0")
        for tn, max_amt in _all.items():
            amts = _pay.get(tn)
            total += sum(amts, Decimal("0")) if amts else max_amt   # 有付款→付款去重相加; 仅分账→取最大
        flow_income[_k] = total

    mirrored = defaultdict(Decimal)
    for (k, original, ref), value in private_refunds.items():
        mirror = enterprise_refunds.get((k, original, ref))
        if (not crossed[k, original] or crossed[k, original] != gross[k]
                or signed_receipts[k, original, "企业号"] or value > crossed[k, original]
                or (mirror is not None and mirror != value)):
            unresolved.add(k)
            blocked_refunds.add(k)
            continue
        if mirror is not None:
            mirrored[k, original] += value
        else:
            actual_refund[k] += value
            flow_nos_by_order.setdefault(k, []).append(f"个体户原交易 {original} 退款 ¥{value}")
    for (k, tn, account), value in reversals.items():
        cross = (account == "企业号" and (k, tn) in transfers
                 and signed_receipts[k, tn, account] == 0 and crossed[k, tn] == value
                 and value == gross[k] == returned[k])
        cross = cross or (account == "企业号" and mirrored[k, tn] == value > 0
                          and (k, tn) in transfers and crossed[k, tn] == gross[k])
        if value > signed_receipts[k, tn, account] and not cross:
            unresolved.add(k)
            blocked_refunds.add(k)
            continue
        actual_refund[k] += value
        flow_nos_by_order.setdefault(k, []).append(f"支付宝原交易 {tn} 退款 ¥{value}")

    # Only the exact original enterprise payment, refund and settlement can
    # correct a stale paid field for this comparison. Never change the order.
    candidates = {k for k in gross if returned[k] > gross[k]
                  and returned[k] == actual_refund[k] == flow_income.get(k)
                  and len(proof_receipts[k]) == 1 and len(full_returns[k]) == 1}
    if candidates:
        settlements = defaultdict(list)
        for no, income, expense, stamp in db.execute(select(
                OrderSettlement.order_no, OrderSettlement.income, OrderSettlement.expense,
                OrderSettlement.settle_time).where(OrderSettlement.order_no.in_(candidates),
                                                   OrderSettlement.entry_type == "交易付款")):
            settlements[no].append((income, expense, stamp))
        for k in candidates:
            tn, amount, t = proof_receipts[k][0]
            if (k not in disallowed_gross and k not in unresolved and amount == returned[k] and full_returns[k] == [(tn, amount)]
                    and settlements[k] == [(amount, zero, t)] and t is not None):
                gross[k] = amount
                order_paid[k] = zero

    # 聚合原件只取客户交易。支付宝在结算表中的镜像、平台扣项不再参与。
    for no, typ, inc, exp, ref in db.execute(select(
        OrderSettlement.order_no, OrderSettlement.entry_type, OrderSettlement.income,
        OrderSettlement.expense, OrderSettlement.pay_no,
    ).where(OrderSettlement.source.in_(("agent", "wechat")),
            OrderSettlement.entry_type.in_(("交易收款", "交易退款(售后)", "交易退款")))):
        k = _okey(no)
        if not k or k not in order_paid:
            continue
        if no != k or not ref or k in _txn_all:
            unresolved.add(k)
            if k in _txn_all:
                continue
        agg_orders.add(k)
        if typ == "交易收款" and inc and inc > 0 and not exp:
            flow_income[k] = flow_income.get(k, zero) + inc
        elif typ != "交易收款" and exp and exp > 0 and not inc:
            actual_refund[k] += exp
        else:
            unresolved.add(k)
        flow_nos_by_order.setdefault(k, []).append(f"聚合结算 {ref} {typ} ¥{inc or exp}")

    if not order_paid and not flow_income and not orphan_income_by_month:
        return _result("revenue_alipay", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无订单营收 / 支付宝订单收入可对账 (空数据)",
        )], db)

    diffs: list[ReconciliationDiff] = []
    verified_keys = set()
    matched_ok = 0
    unmatched_paid_by_month: dict[str, Decimal] = {}   # 没配到任何流水的订单 → 月兜底
    settling_recent = Decimal("0")                     # 下单<45天、担保放款未到 → 不计兜底(避免假正差)
    settling_cutoff = today - timedelta(days=_SETTLEMENT_WINDOW_DAYS)
    for k, paid in order_paid.items():
        got = flow_income.get(k)
        if got is None:
            if paid > 0:
                _od = order_date_by_key.get(k)
                # 有买家确收时间时与逐单缺款检查共用宽限期。缺确收时间才沿用下单窗口。
                recent = awaiting_release.get(k, _od is not None and _od >= settling_cutoff)
                if recent or order_status_by_key.get(k) in ("paid", "shipped"):
                    settling_recent += paid
                    continue
                mk = order_month.get(k, "(无日期)")
                unmatched_paid_by_month[mk] = unmatched_paid_by_month.get(mk, Decimal("0")) + paid
            continue
        receipts = got
        got -= actual_refund[k]
        diff = got - paid
        txns = flow_txns_by_order.get(k, [])
        has_mirror_only = any(tn not in _txn_pay.get(k, {}) for tn in _txn_all.get(k, {}))
        if (k not in unresolved and not has_mirror_only and len(txns) == len(set(txns))
                and receipts == gross[k] and actual_refund[k] == returned[k]
                and zero <= returned[k] <= gross[k] and gross[k] > 0):
            verified_keys.add(k)
        # An archived split-return document may explain equal net and different gross amounts.
        if (not diff and k not in unresolved and k not in disallowed_gross and not has_mirror_only
                and len(txns) == len(proof_receipts[k]) == len(full_returns[k]) == 1
                and gross[k] > receipts and actual_refund[k] > 0
                and full_returns[k] == [(proof_receipts[k][0][0], actual_refund[k])]
                and _verified_split_return(db, k, gross[k], returned[k], receipts,
                                           actual_refund[k], proof_receipts[k][0][0])):
            verified_keys.add(k)
            matched_ok += 1
            continue
        conflict = (actual_refund[k] > 0 and (actual_refund[k] != returned[k] or receipts != gross[k])) or (
            k in unresolved and (k in agg_orders or k in blocked_refunds or diff == 0 and actual_refund[k] > 0))
        sev = "warning" if conflict else _classify(diff, base=paid, abs_floor=Decimal("50"))
        if sev == "ok":
            matched_ok += 1
            continue
        # 淘金币豁免 (用户拍板 2026-06-21): 支付宝该单收入 > 实付 的"小额正差" = 平台淘金币补贴
        # —— 客户用淘金币抵扣→实付是抵扣后净额, 平台把淘金币打给店铺→支付宝收入 = 实付 + 淘金币。
        # 仅 单条客户付款(无同号重复入库) 且 正差 ≤ 实付×20% 才豁免; "重复流水"(差≈100%、同号付款
        # 重复入库, 去重bug)仍要报, "真短收"(支付宝<实付, 差为负)也仍要报。
        # 真重复入库 = 同交易号"且同金额"出现多次(去重bug); 担保交易正常的"收入+分账"是同号"不同额", 不算
        # (2026-06-23 修: 旧版只看交易号 → 误把正常收入+分账判成重复, 错误关掉了平台券/淘金币正差豁免)。
        _txns = flow_txns_by_order.get(k, [])   # 元素 = (交易号, 金额) 对
        _dup_flow = len(_txns) != len(set(_txns))
        if not conflict and not returned[k] and diff > 0 and not _dup_flow and paid > 0 and diff <= paid * _TAOJINBI_MAX_RATIO:
            matched_ok += 1
            continue
        msg = (f"订单 {k} 实付 ¥{gross[k]}、退款 ¥{returned[k]}，"
               f"账单收款 ¥{receipts}、已配退款 ¥{actual_refund[k]}，净差 ¥{diff}")
        if conflict:
            msg += "，收退明细或来源冲突，须复核"
        if _dup_flow:
            msg += " (疑同号付款流水重复入库, 非淘金币)"
        diffs.append(ReconciliationDiff(key=k, expected=paid, actual=got, diff=diff,
                                        severity=sev, message=msg,
                                        related_records=[f"订单号 {k}"] + flow_nos_by_order.get(k, [])[:20]))
        if record_exceptions:
            _record_exception(db, rule="revenue_alipay", key=k, diff_amount=diff, message=msg)

    diffs.insert(0, ReconciliationDiff(
        key="逐单配对", expected=None, actual=None, diff=None, severity="ok",
        message=f"逐单配对一致 {matched_ok} 单 (差额≤容差不逐条列出)",
    ))
    if settling_recent > 0:
        diffs.append(ReconciliationDiff(
            key="结算窗口内待放款", expected=settling_recent, actual=None, diff=None, severity="ok",
            message=f"尚未签收或仍在结算等待期内的订单实付 ¥{settling_recent} "
                    f"已排除出月度兜底(回款到账后自然配上, 非异常)。",
        ))
    # 月度兜底: 两侧各自配不上的部分按月对照 (到账跨月/未导流水/未导订单)
    for mk in sorted(set(unmatched_paid_by_month) | set(orphan_income_by_month)):
        exp = unmatched_paid_by_month.get(mk, Decimal("0"))
        act = orphan_income_by_month.get(mk, Decimal("0"))
        diff = act - exp
        sev = _classify(diff, base=exp, abs_floor=Decimal("50"))
        msg = (f"{mk} (月度兜底, 仅未逐单配对部分): 未配到流水的订单实付 ¥{exp}, "
               f"未配到订单的支付宝收入 ¥{act}, 差 ¥{diff}")
        diffs.append(ReconciliationDiff(key=f"{mk} 兜底", expected=exp, actual=act,
                                        diff=diff, severity=sev, message=msg,
                                        related_records=orphan_flow_nos_by_month.get(mk, [])[:30]))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="revenue_alipay", key=f"{mk} 兜底", diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    result = _result("revenue_alipay", period_start, period_end, diffs, db)
    result._verified_keys = frozenset(verified_keys)
    return result


# -------- Rule 8: 经营支出对账 (日常经营/人员外包/品牌营销 ↔ 支付宝) --------

def _alipay_flow_amount_map(db: Session) -> dict[str, Decimal]:
    """transaction_no → 支出合计 (仅 amount<0 的行, 取绝对值累加)。用于按流水号反查实付。

    修 (2026-07-10): 支付宝同一交易号下常有多笔子流水(库唯一键本就允许, 如 -109.98玻璃/-2260备货/
    -0.02尾差 共号), 原实现 `out[no]=abs(amt)` 同号互相覆盖只留最后一行, 且收入行(+2080"岩板费")
    也被当支出 → 采购对账 2026-06 假差 +2150/+1790。改: 只累加支出行。
    修 (2026-07-12): 内部划转(internal_transfer)按【混合号才剔】处理 —
    - 混合号(内部腿与真实付款共交易号, 如 主力号→爱群号充"岩板费"-2080 与 爱群号付*丽-290
      共号): 只计真实腿, 内部腿是污染(假差+2080; 07-10 它是错符号收入行侥幸被跳, 符号修对后现形)。
    - 纯内部号(该号只有内部划转腿): 仍计。业务表(外包工资/员工代购采购/中转实付如方菲送装)
      点名引用它作实付证据, 且下游腿不在账内(工资归个人/爱群微信现金付装工), 一刀切排除会让
      李爱群每月工资、佳英每笔代购都假差一次 → 反复人工定夺, 违背治本。"""
    out: dict[str, Decimal] = {}
    internal_only: dict[str, Decimal] = {}
    for no, amt, rt in db.execute(
        select(AlipayFlow.transaction_no, AlipayFlow.amount, AlipayFlow.reconciliation_type).where(
            AlipayFlow.transaction_no.isnot(None), AlipayFlow.transaction_no != "",
        )
    ).all():
        if not no or amt is None or amt >= 0:
            continue
        if (rt or "") == "internal_transfer":
            internal_only[no] = internal_only.get(no, Decimal("0")) + (-Decimal(amt))
        else:
            out[no] = out.get(no, Decimal("0")) + (-Decimal(amt))
    for no, amt in internal_only.items():
        if no not in out:   # 纯内部号才计; 混合号只留真实腿
            out[no] = amt
    return out


def run_operating_expense(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """日常经营 + 人员外包 + 品牌营销 三表支出 ↔ 支付宝 (按 alipay_flow_no 匹配)。

    逻辑:
    - 有 alipay_flow_no 且流水存在 → 比对金额是否一致 (汇总到按月差异);
    - 有 alipay_flow_no 但流水找不到 → 写 warning (可能录错号或流水未导入);
    - 无 alipay_flow_no → 跳过 (字段可选, 不强制填写, 不写异常).
    """
    flow_map = _alipay_flow_amount_map(db)

    do_stmt = select(DailyOperation)
    op_stmt = select(OutsourcingExpense)
    bm_stmt = select(BrandMarketing)
    if period_start:
        do_stmt = do_stmt.where(DailyOperation.record_date >= period_start)
        op_stmt = op_stmt.where(OutsourcingExpense.payment_date >= period_start)
        bm_stmt = bm_stmt.where(BrandMarketing.payment_date >= period_start)
    if period_end:
        do_stmt = do_stmt.where(DailyOperation.record_date <= period_end)
        op_stmt = op_stmt.where(OutsourcingExpense.payment_date <= period_end)
        bm_stmt = bm_stmt.where(BrandMarketing.payment_date <= period_end)

    records: list[tuple[str, Optional[date], Decimal, Optional[str], str]] = []
    linked: dict[str, int] = {"日常经营": 0, "人员外包": 0, "品牌营销": 0}
    total: dict[str, int] = {"日常经营": 0, "人员外包": 0, "品牌营销": 0}
    for r in db.execute(do_stmt).scalars().all():
        total["日常经营"] += 1
        if r.alipay_flow_no:  # 只处理有流水号的记录
            linked["日常经营"] += 1
            records.append(("日常经营", r.record_date, Decimal(r.amount or 0), r.alipay_flow_no, f"日常#{r.id}"))
    for r in db.execute(op_stmt).scalars().all():
        total["人员外包"] += 1
        if r.alipay_flow_no:
            linked["人员外包"] += 1
            records.append(("人员外包", r.payment_date, Decimal(r.amount or 0), r.alipay_flow_no, f"外包#{r.id}({r.payee})"))
    for r in db.execute(bm_stmt).scalars().all():
        total["品牌营销"] += 1
        if r.alipay_flow_no:
            linked["品牌营销"] += 1
            records.append(("品牌营销", r.payment_date, Decimal(r.actual_spend or 0), r.alipay_flow_no, f"品牌#{r.id}"))

    if not records:
        return _result("operating_expense", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无已关联支付宝流水号的经营记录可对账 (填写 alipay_flow_no 后自动启用)",
        )], db)

    # 只对"有流水号但流水找不到"的记录报 warning；有流水且匹配则按月汇总差异
    expected: dict[str, Decimal] = {}
    actual: dict[str, Decimal] = {}
    op_records_by_month: dict[str, list[str]] = {}   # 月 → 该月明细(源记录+流水号), 供核对
    diffs: list[ReconciliationDiff] = []
    for source, d, amt, flow_no, key in records:
        if amt <= 0:
            continue
        month = _month_key(d) or "(无日期)"
        expected[month] = expected.get(month, Decimal("0")) + amt
        op_records_by_month.setdefault(month, []).append(f"[{source}]{key} ¥{amt} 支付宝流水{flow_no}")
        if flow_no in flow_map:
            actual[month] = actual.get(month, Decimal("0")) + flow_map[flow_no]
        else:
            # 号在库但不在支出map = 该流水是收入方向/内部划转 → 大概率符号错(主力号符号丢失病灶)
            # 或类型待核, 与"号不存在"分开报, 一眼定位 (2026-07-12: 日常#476 +75 曾被报成"无对应记录")
            if db.execute(select(AlipayFlow.id).where(
                    AlipayFlow.transaction_no == flow_no).limit(1)).first() is not None:
                msg = (f"[{source}] {key}: 流水号 {flow_no} 在库但无支出方向金额"
                       f"(收入方向/内部划转) — 符号疑似错误或核销类型待核")
                related = [f"[{source}]{key} ¥{amt}", f"支付宝流水号 {flow_no} (在库, 方向不符)"]
            else:
                # 有流水号但在支付宝表里找不到: 可能号录错 或 流水未导入
                msg = f"[{source}] {key}: 流水号 {flow_no} 无对应支付宝记录, 请确认号码或补导入流水"
                related = [f"[{source}]{key} ¥{amt}", f"支付宝流水号 {flow_no} (查无)"]
            diffs.append(ReconciliationDiff(
                key=key, expected=amt, actual=None, diff=None, severity="warning", message=msg,
                related_records=related,
            ))
            if record_exceptions:
                _record_exception(db, rule="operating_expense", key=key, diff_amount=amt, message=msg)

    for month in sorted(set(expected) | set(actual)):
        exp = expected.get(month, Decimal("0"))
        act = actual.get(month, Decimal("0"))
        diff = act - exp
        sev = _classify(diff, base=exp)
        msg = f"{month}: 经营已关联支出 ¥{exp}, 支付宝实付 ¥{act}, 差 ¥{diff}"
        diffs.append(ReconciliationDiff(
            key=month, expected=exp, actual=act, diff=diff, severity=sev, message=msg,
            related_records=op_records_by_month.get(month, [])[:30],
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="operating_expense", key=month, diff_amount=diff, message=msg)

    # 对账建议 11: 未挂流水号的记录不在对账范围内 — 显示覆盖率, 防"没报差异=都对上了"的错觉
    cover_parts = []
    for src in ("日常经营", "人员外包", "品牌营销"):
        if total[src]:
            cover_parts.append(f"{src} {linked[src]}/{total[src]}")
    if cover_parts:
        total_all = sum(total.values())
        linked_all = sum(linked.values())
        pct = (linked_all / total_all * 100) if total_all else 100
        diffs.append(ReconciliationDiff(
            key="覆盖率", expected=None, actual=None, diff=None,
            severity="ok" if pct >= 80 else "warning",
            message=(f"流水号覆盖率 {pct:.0f}% ({'; '.join(cover_parts)}) — "
                     f"未挂流水号的 {total_all - linked_all} 条不在对账范围, 建议补录流水号。"),
        ))
    if record_exceptions:
        db.flush()
    return _result("operating_expense", period_start, period_end, diffs, db)


# -------- Rule 9: 采购付款对账 (配件采购单 ↔ 支付宝) --------

def _purchase_summary_mirrors(db, rows, cutoff):
    """Use the same full evidence checks as the shadow ledger, including returns and inventory."""
    from collections import Counter
    counts = Counter(r.alipay_flow_no for r in rows if r.alipay_flow_no)
    numbers = {number for number, n in counts.items() if n >= 3}
    if not numbers:
        return {}
    from app.models.inventory import PartReturn
    from app.models.inventory_lock import InventoryLockLedger
    from app.models.order import OrderAccessoryItem
    from app.models.purchase_cost_link import PurchaseCostLink, PurchaseCostSource
    from app.services.unified_finance_purchase_evidence import purchase_mirrors
    from app.services.unified_finance_source import _jsonable

    purchases = [r for r in rows if r.alipay_flow_no in numbers]
    ids = [r.id for r in purchases]
    order_numbers = [r.purchase_no for r in purchases]

    def extract(row):
        return _jsonable({col.name: getattr(row, col.key) for col in row.__table__.columns})

    tables = {
        "part_purchases": [extract(r) for r in purchases],
        "alipay_flows": [extract(r) for r in db.scalars(
            select(AlipayFlow).where(AlipayFlow.transaction_no.in_(numbers)))],
        "part_returns": db.execute(select(PartReturn.related_purchase_no).where(
            PartReturn.related_purchase_no.in_(order_numbers))).mappings().all(),
        "inventory_lock_ledger": db.execute(select(
            InventoryLockLedger.source_id, InventoryLockLedger.source_kind
        ).where(InventoryLockLedger.source_id.in_(ids))).mappings().all(),
    }
    for column in (PurchaseCostLink.purchase_id, PurchaseCostSource.purchase_id,
                   OrderAccessoryItem.part_purchase_id):
        tables[column.class_.__tablename__] = db.execute(
            select(column).where(column.in_(ids))).mappings().all()
    return purchase_mirrors(tables, cutoff.isoformat())


def run_purchase_payment(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """配件采购单 ↔ 支付宝 (按 alipay_flow_no 匹配)。

    应付 = 采购单 total_amount (缺则 amount); 按 payment_date(缺则 purchase_date) 月聚合。
    实付 = 按 alipay_flow_no 匹配到的支付宝支出。
    已标记付款 (payment_status 含 '付') 但无流水号 → orphan(差异)，写异常。
    """
    flow_map = _alipay_flow_amount_map(db)

    stmt = select(PartPurchase)
    rows = db.execute(stmt).scalars().all()
    if not rows:
        return _result("purchase_payment", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无配件采购单可对账 (空数据)",
        )], db)

    expected: dict[str, Decimal] = {}
    actual: dict[str, Decimal] = {}
    mirrors = _purchase_summary_mirrors(db, rows, period_end or datetime.now(ZoneInfo("Asia/Shanghai")).date())
    pp_records_by_month: dict[str, list[str]] = {}   # 月 → 采购单+流水号明细, 供核对
    diffs: list[ReconciliationDiff] = []
    _seen_flow_nos: set[str] = set()   # 多张采购单合付同一笔流水(同号) → 实付整号只计一次, 防双算
    for p in rows:
        d = p.payment_date or p.purchase_date
        if period_start and (d is None or d < period_start):
            continue
        if period_end and (d is None or d > period_end):
            continue
        amt = Decimal(p.total_amount if p.total_amount is not None else (p.amount or 0))
        if amt <= 0:
            continue
        month = _month_key(d) or "(无日期)"
        if str(p.id) in mirrors:
            pp_records_by_month.setdefault(month, []).insert(
                0, f"采购单 {p.purchase_no} 为同笔付款汇总，已按完整纸单明细核对，不再叠加")
            continue
        if p.alipay_flow_no and p.alipay_flow_no in flow_map:
            # 有流水且能匹配 → 计入月度汇总对比。实付按流水号只计一次
            # (2026-07-10: 同一交易号下多笔子流水对应多张采购单, 原逻辑每张单都加整号金额 → 双算,
            #  实测 2026-06 玻璃109.98+备货2260 共号, 2260 被算两遍报假差 +2150.02)。
            expected[month] = expected.get(month, Decimal("0")) + amt
            if p.alipay_flow_no not in _seen_flow_nos:
                _seen_flow_nos.add(p.alipay_flow_no)
                actual[month] = actual.get(month, Decimal("0")) + flow_map[p.alipay_flow_no]
            pp_records_by_month.setdefault(month, []).append(
                f"采购单 {p.purchase_no} ¥{amt} 支付宝流水{p.alipay_flow_no}")
        elif "付" in (p.payment_status or "") and not p.alipay_flow_no:
            # 已标记付款但未填流水号 → 独立 warning, 不进月度汇总 (避免双重计数)
            msg = f"采购单 {p.purchase_no}: 已标记付款 ¥{amt} 但未填支付宝流水号"
            diffs.append(ReconciliationDiff(
                key=p.purchase_no, expected=amt, actual=None, diff=None, severity="warning", message=msg,
                related_records=[f"采购单 {p.purchase_no} ¥{amt}", "支付宝流水号: 未填"],
            ))
            if record_exceptions:
                _record_exception(db, rule="purchase_payment", key=p.purchase_no, diff_amount=amt, message=msg)
        elif p.alipay_flow_no and p.alipay_flow_no not in flow_map:
            # 填了流水号但流水找不到 → 独立 warning, 不进月度汇总
            msg = f"采购单 {p.purchase_no}: 流水号 {p.alipay_flow_no} 无对应支付宝记录"
            diffs.append(ReconciliationDiff(
                key=p.purchase_no, expected=amt, actual=None, diff=None, severity="warning", message=msg,
                related_records=[f"采购单 {p.purchase_no} ¥{amt}", f"支付宝流水号 {p.alipay_flow_no} (查无)"],
            ))
            if record_exceptions:
                _record_exception(db, rule="purchase_payment", key=p.purchase_no, diff_amount=amt, message=msg)
        # 未付款且无流水号 → 跳过, 正常状态

    for month in sorted(set(expected) | set(actual)):
        exp = expected.get(month, Decimal("0"))
        act = actual.get(month, Decimal("0"))
        diff = act - exp
        sev = _classify(diff, base=exp)
        msg = f"{month}: 采购应付 ¥{exp}, 支付宝匹配 ¥{act}, 差 ¥{diff}"
        diffs.append(ReconciliationDiff(
            key=month, expected=exp, actual=act, diff=diff, severity=sev, message=msg,
            related_records=pp_records_by_month.get(month, [])[:30],
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="purchase_payment", key=month, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result("purchase_payment", period_start, period_end, diffs, db)


def _count_open_exceptions(db: Session, rule: str) -> int:
    """统计异常池中本对账规则尚未解决的条数."""
    from sqlalchemy import func as _func
    from app.models.exception import DataException
    row = db.execute(
        select(_func.count(DataException.id)).where(
            DataException.source_table == "reconciliation",
            DataException.source_pk.like(f"{rule}:%"),
            DataException.status == "open",
        )
    ).scalar_one()
    return int(row or 0)


def _result(rule, ps, pe, diffs, db: Optional[Session] = None) -> ReconciliationResult:
    unresolved = _count_open_exceptions(db, rule) if db is not None else 0
    return ReconciliationResult(
        rule=rule,
        period_start=ps,
        period_end=pe,
        total_diffs=len(diffs),
        ok_count=sum(1 for d in diffs if d.severity == "ok"),
        warning_count=sum(1 for d in diffs if d.severity == "warning"),
        error_count=sum(1 for d in diffs if d.severity == "error"),
        diffs=diffs,
        unresolved_count=unresolved,
    )


# -------- Rule 10/11/12: 代付台账对账 (补单佣金 / 补单快递 / 售后 实付 ↔ 订单应摊) --------

def _prepay_income_by_month(db: Session, category: str,
                            ps: Optional[date], pe: Optional[date]) -> dict[str, Decimal]:
    """代付台账某类的实付(进项)按月。"""
    stmt = select(PrepayLedger.pay_date, PrepayLedger.amount).where(PrepayLedger.category == category)
    if ps:
        stmt = stmt.where(PrepayLedger.pay_date >= ps)
    if pe:
        stmt = stmt.where(PrepayLedger.pay_date <= pe)
    return _sum_by_month(db.execute(stmt).all())


# 补单佣金按当日总和转给徐晶晶(用户拍板 2026-06-23): 支付宝备注 "M.D-Y" = 当日补单佣金实付,
# "M.D-b流水" = 当日货款本金(非佣金, 跳过)。代付台账没登记佣金时, 用徐晶晶支付宝 Y 转账当实付凭据。
# 合并备注(2026-06-23): 多日佣金并一笔转时备注作 "M.D.D-Y"/"M.D-M.D-Y"(如 3.21.22-Y = 3.21+3.22),
# 旧正则只认单日 → 这类整笔漏算、那几天误报"没付"。放宽: 抓首个日期定月份/业务日, 中间允许多日与
# 连字符, 末尾 -Y。b流水(订单额)备注不含 -Y, 自然排除, 不会误并进佣金。
_XJJ_Y_RE = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})[\d.\-]*-Y")


def _xjj_commission_paid_by_month(db: Session, ps: Optional[date], pe: Optional[date]) -> dict[str, Decimal]:
    """徐晶晶支付宝里 备注 'M.D-Y' 的转账 = 当日补单佣金实付, 按补单月(remark 日期)汇总。"""
    out: dict[str, Decimal] = {}
    rows = db.execute(
        select(AlipayFlow.amount, AlipayFlow.remark, AlipayFlow.transaction_time).where(
            AlipayFlow.counterparty.like("%晶晶%"), AlipayFlow.remark.isnot(None))
    ).all()
    for amt, rmk, txn in rows:
        m = _XJJ_Y_RE.match(rmk or "")
        if not m:
            continue
        mon, day = int(m.group(1)), int(m.group(2))
        ty = txn.year if txn else date.today().year
        year = ty - 1 if (txn and mon == 12 and txn.month == 1) else ty   # 跨年(补单12月/付款1月)回退一年
        try:
            d = date(year, mon, day)
        except ValueError:
            continue
        if (ps and d < ps) or (pe and d > pe):
            continue
        key = _month_key(d) or "(无日期)"
        out[key] = out.get(key, Decimal("0")) + abs(Decimal(str(amt or 0)))
    return out


def _refill_commission_paid_by_month(
    db: Session, ps: Optional[date], pe: Optional[date],
) -> dict[str, Decimal]:
    """徐晶晶备注转款 + 唯一精确匹配的替代收款方佣金，按补单业务月汇总。"""
    out = _xjj_commission_paid_by_month(db, ps, pe)
    all_amt, all_comm, _, _ = _refill_expected_totals(db)
    dated_amt, dated_comm = _dated_refill_transfers(db)
    assignments = _infer_alternate_refill_assignments(
        db, all_amt, all_comm, dated_amt, dated_comm, include_verified_splits=True,
    )
    for row in assignments:
        if row.kind != "commission":
            continue
        if (ps and row.business_date < ps) or (pe and row.business_date > pe):
            continue
        key = _month_key(row.business_date) or "(无日期)"
        out[key] = out.get(key, Decimal("0")) + row.amount
    return out


def _run_prepay(db: Session, *, rule: RuleName, category: str,
                billed_by_month: dict[str, Decimal],
                ps: Optional[date], pe: Optional[date], record_exceptions: bool,
                noun: str = "费用", source_hint: str = "业务表",
                annual: bool = False, suppress_zero_paid: bool = False,
                extra_paid_by_month: Optional[dict[str, Decimal]] = None,
                paid_hint: str = "代付台账") -> ReconciliationResult:
    """通用: 应摊(出项, billed_by_month) ↔ 实付(进项: 代付台账 + extra_paid_by_month)。差额=实付-应摊。

    noun/source_hint 用于把差异说明写成人话 (用户反馈"应摊¥300"看不懂)。
    annual=True: 按年聚合比对(年结口径, 不逐月报)。
    suppress_zero_paid=True: 实付还没登记(实付0)时不报差(年结未结); 实付登记后再比对 (用户 2026-06-22)。
    extra_paid_by_month: 代付台账之外的实付凭据 (补单佣金=徐晶晶支付宝Y转账, 用户拍板 2026-06-23)。
    """
    paid = _prepay_income_by_month(db, category, ps, pe)
    if extra_paid_by_month:
        for _k, _v in extra_paid_by_month.items():
            paid[_k] = paid.get(_k, Decimal("0")) + _v
    period_word = "月"
    if annual:
        def _by_year(d: dict[str, Decimal]) -> dict[str, Decimal]:
            out: dict[str, Decimal] = {}
            for k, v in d.items():
                y = (k or "")[:4] or "(无年)"
                out[y] = out.get(y, Decimal("0")) + v
            return out
        billed_by_month = _by_year(billed_by_month)
        paid = _by_year(paid)
        period_word = "年"
    if not billed_by_month and not paid:
        return _result(rule, ps, pe, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无订单应摊 / 代付台账数据可对账 (导入代付台账后启用)",
        )], db)
    diffs: list[ReconciliationDiff] = []
    for key in sorted(set(billed_by_month) | set(paid)):
        exp = billed_by_month.get(key, Decimal("0"))   # 应摊
        act = paid.get(key, Decimal("0"))               # 实际代付
        diff = act - exp
        sev = _classify(diff, base=exp)
        if suppress_zero_paid and act == 0:
            sev = "ok"   # 年结口径: 代付台账未实付=未到年结, 不报差 (用户 2026-06-22)
        msg = (f"{key} {period_word}{noun}: {source_hint}里登记该{period_word}共 ¥{exp} (=应摊), "
               f"{paid_hint}里实际付出 ¥{act}, 两边差 ¥{diff}。")
        if act == 0 and exp > 0:
            msg += (" (年结口径: 未到年结/未实付, 暂不报差; 年结实付登记后再比对)"
                    if suppress_zero_paid else
                    f" 实付为 0 通常是该月 {paid_hint} 还没导入, 或这笔钱没走这个渠道。")
        elif exp == 0 and act > 0:
            msg += f" 应摊为 0 说明{source_hint}里没登记这笔, 请补录或核对月份归属。"
        diffs.append(ReconciliationDiff(key=key, expected=exp, actual=act, diff=diff, severity=sev, message=msg))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule=rule, key=key, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    return _result(rule, ps, pe, diffs, db)


def run_refill_commission_payout(db: Session, *, period_start=None, period_end=None,
                                 record_exceptions: bool = True) -> ReconciliationResult:
    """补单佣金: 订单应摊 RefillRecord.commission ↔ 实付 (代付台账 + 徐晶晶支付宝Y转账, 按月)。

    用户拍板 2026-06-23: 补单佣金按当日总和转给徐晶晶, 凭据在支付宝(备注 M.D-Y), 代付台账常为空;
    故把徐晶晶支付宝 Y 转账并入实付源 → 已付的月份(如4月¥2475)自动对平, 漏记的月份显真实差额。
    """
    stmt = select(RefillRecord.refill_date, RefillRecord.commission).where(RefillRecord.commission.isnot(None))
    if period_start:
        stmt = stmt.where(RefillRecord.refill_date >= period_start)
    if period_end:
        stmt = stmt.where(RefillRecord.refill_date <= period_end)
    billed = _sum_by_month(db.execute(stmt).all())
    paid = _refill_commission_paid_by_month(db, period_start, period_end)
    return _run_prepay(db, rule="refill_commission_payout", category="refill_commission",
                       billed_by_month=billed, ps=period_start, pe=period_end, record_exceptions=record_exceptions,
                       noun="补单佣金", source_hint="补单记录(佣金字段)",
                       extra_paid_by_month=paid, paid_hint="代付台账+已识别补单佣金转款")


def run_refill_express_payout(db: Session, *, period_start=None, period_end=None,
                              record_exceptions: bool = True) -> ReconciliationResult:
    """补单快递: 订单应摊 RefillRecord.refill_freight ↔ 代付台账 refill_express 实付。
    年结口径 (用户 2026-06-22): 补单运费按年结算, 不逐月报; 代付台账未实付(年结未结)时不报差,
    年结实付登记后按年比对, 对不上才报。"""
    stmt = select(RefillRecord.refill_date, RefillRecord.refill_freight).where(RefillRecord.refill_freight.isnot(None))
    if period_start:
        stmt = stmt.where(RefillRecord.refill_date >= period_start)
    if period_end:
        stmt = stmt.where(RefillRecord.refill_date <= period_end)
    billed = _sum_by_month(db.execute(stmt).all())
    return _run_prepay(db, rule="refill_express_payout", category="refill_express",
                       billed_by_month=billed, ps=period_start, pe=period_end, record_exceptions=record_exceptions,
                       noun="补单快递费", source_hint="补单记录(补单运费字段)",
                       annual=True, suppress_zero_paid=True)


def run_aftersales_payout(db: Session, *, period_start=None, period_end=None,
                          record_exceptions: bool = True) -> ReconciliationResult:
    """按售后月份逐笔核证。仅栏目对账，不写现金和利润。"""
    from app.services.aftersales_payout_review import compare
    diffs = []
    for key, row in compare(db, period_start, period_end).items():
        expected, actual = row["expected"] - row["discount"], row["paid"]
        diff = actual - expected
        severity = _classify(diff, base=expected)
        msg = (f"{key} 售后费用 ¥{row['expected']}，已核立减 ¥{row['discount']}，"
               f"应付 ¥{expected}，实付 ¥{actual}，差额 ¥{diff}。"
               f"原单退款 ¥{row['refunds']} 不重复计赔付。")
        if row["conflicts"]:
            msg += "、".join(row["conflicts"])
            if severity == "ok":
                severity = "warning"
        diffs.append(ReconciliationDiff(key, expected, actual, diff, severity, msg, row["refs"]))
        if record_exceptions and severity != "ok":
            _record_exception(db, rule="aftersales_payout", key=key, diff_amount=diff, message=msg)
    if not diffs:
        diffs.append(ReconciliationDiff("all", None, None, None, "not_available", "无售后或代付记录。"))
    if record_exceptions:
        db.flush()
    return _result("aftersales_payout", period_start, period_end, diffs, db)


# -------- Rule 13: 退款闭环 (订单退款应退 ↔ 支付宝实际退款流出) --------

def run_refund_reconciliation(db: Session, *, period_start=None, period_end=None,
                              record_exceptions: bool = True) -> ReconciliationResult:
    """核对有退款日的订单和已标为退款流出的付款。缺日期不能按月猜配。

    企业号仅按完整原交易号与订单凭证找回漏标的退款。原单未写日期时，
    还要有单独记录的应退及原付款，不用付款本身反推应退。只读，不改账。
    """
    from collections import defaultdict, Counter

    tz = ZoneInfo("Asia/Shanghai")

    def day(row):
        t = row.transaction_time
        return (t.astimezone(tz) if t and t.tzinfo else t).date() if t else None

    def inside(d):
        return (not period_start or bool(d and d >= period_start)) and (not period_end or bool(d and d <= period_end))

    billed, paid = defaultdict(Decimal), defaultdict(Decimal)
    dated, outgoing = defaultdict(set), defaultdict(set)
    credits, debits = defaultdict(list), defaultdict(list)
    uncertain = set()
    private = defaultdict(list)
    cash = db.execute(select(AlipayFlow.id, AlipayFlow.account, AlipayFlow.transaction_type,
        AlipayFlow.transaction_no, AlipayFlow.platform_order_no, AlipayFlow.related_order_no,
        AlipayFlow.reconciliation_type, AlipayFlow.amount, AlipayFlow.transaction_time, AlipayFlow.remark)
        .where(or_(AlipayFlow.account.in_(("企业号", "个体户私账")), AlipayFlow.reconciliation_type == "refund_out")))
    for f in cash:
        d = day(f)
        category, tx, ref = f.reconciliation_type, f.transaction_no or "", f.related_order_no or ""
        if category == "refund_out" and inside(d):
            mk = _month_key(d) or "(无日期)"
            if f.amount is None or f.amount >= 0:
                uncertain.add(mk)
                paid[mk] += Decimal(0)
            else:
                paid[mk] -= f.amount
                outgoing[mk].add(f.id)
        if f.account == "个体户私账" and d and f.amount:
            oid = f.platform_order_no or ""
            if (f.transaction_type == "收入" and category in ("customer_payment", "refund_in")
                    and f.amount > 0 and re.fullmatch(r"[0-9]{16,40}", tx) and ref == "T200P" + oid):
                private[oid, tx].append(f)
            elif (category == "refund_out" and f.transaction_type == "退款" and f.amount < 0
                  and re.fullmatch(r"[0-9]{15,22}", oid) and re.fullmatch(oid + r"_[0-9]+", ref)
                  and tx.partition("*")[2] == ref):
                debits[oid].append(f)
            continue
        if f.account != "企业号" or not d or not f.amount or not re.fullmatch(r"[0-9]{16,40}", tx):
            continue
        if f.transaction_type == "交易付款" and f.amount > 0 and ref.startswith("T200P"):
            if f.platform_order_no in (None, "", ref[5:]):
                credits[ref[5:], tx].append(f)
            continue
        m = re.search(r"(售后退款|保证金退款|售后支付)-([0-9]+)-T200P([0-9]{15,22})$", f.remark or "")
        if not m or m[2] != tx or f.amount >= 0 or f.platform_order_no not in (None, "", m[3]):
            continue
        oid = m[3]
        if m[1] == "售后退款":
            if (f.transaction_type != "交易退款" or category not in ("refund", "refund_out")
                    or not re.fullmatch(oid + r"_[0-9]+", ref)):
                continue
        elif (ref != "T200P" + oid or f.transaction_type != "其它"
              or category not in (("aftersales",) if m[1] == "售后支付" else ("refund", "refund_out"))):
            continue
        debits[oid].append(f)

    evidence = defaultdict(list)
    for no, tx, amount in db.execute(select(AfterSales.platform_order_no, AfterSales.alipay_flow_no,
                                           AfterSales.direct_compensation).where(AfterSales.direct_compensation > 0)):
        evidence[no].append((tx, amount))

    covered_dates, covered_cash = defaultdict(set), defaultdict(set)
    orders = db.execute(select(Order.id, Order.order_no, Order.order_date, Order.refund_date,
                               Order.refund_amount, Order.is_refill, Order.platform, Order.paid_amount)
                        .where(or_(Order.refund_amount > 0, Order.order_no.in_(list(debits))))).all()
    owners = Counter(o.order_no for o in orders)
    for o in orders:
        oid, d, amount = o.order_no, o.refund_date, o.refund_amount or Decimal(0)
        stored = amount > 0 and inside(d)
        if stored:
            mk = _month_key(d) or "(无日期)"
            billed[mk] += amount
            dated[mk].add(o.id)
        entries = debits.get(oid, ())
        if (not entries or owners[oid] != 1 or o.platform != "淘宝" or o.is_refill
                or not o.order_date or len({f.transaction_no for f in entries}) != 1):
            continue
        tx = entries[0].transaction_no
        total = -sum(f.amount for f in entries)
        first_debit = min(day(f) for f in entries)
        if entries[0].account == "个体户私账":
            originals = private[oid, tx.partition("*")[0]]
            if not d or len(entries) != 1 or len(originals) != 1:
                continue
        else:
            originals = credits[oid, tx]
            prior = private[oid, tx]
            if prior:
                # Old private receipt, later guarantee refund after account migration.
                if (originals or not d or len(prior) != 1 or len(entries) != 1
                        or prior[0].reconciliation_type != "refund_in"
                        or prior[0].amount != total or total != o.paid_amount
                        or "保证金退款-" not in (entries[0].remark or "")):
                    continue
                originals = prior
        if (not originals or any(not o.order_date <= day(r) <= first_debit for r in originals)
                or len({r.amount for r in originals}) != len(originals)
                or total > sum(r.amount for r in originals)
                or len({(day(f), f.amount) for f in entries}) != len(entries)):
            continue
        if d:
            if amount != total or any(day(f) != d for f in entries):
                continue
        else:
            # Undated guarantee returns need their own positive, equal-size
            # receipt(s) and a separate order/after-sales confirmation.
            if (any(f.reconciliation_type != "refund_out" or "保证金退款-" not in (f.remark or "") for f in entries)
                    or sorted(r.amount for r in originals if r.reconciliation_type == "refund_in")
                    != sorted(-f.amount for f in entries)
                    or not o.paid_amount or total > o.paid_amount):
                continue
            if amount:
                if amount != total:
                    continue
            elif (len(evidence[oid]) != 1 or evidence[oid][0][0] != tx
                  or evidence[oid][0][1] not in [-f.amount for f in entries]
                  or sum(r.amount for r in originals) != o.paid_amount):
                continue
            if stored:
                billed["(无日期)"] -= amount
                dated["(无日期)"].discard(o.id)
        for f in entries:
            if not inside(day(f)):
                continue
            mk = _month_key(day(f))
            if not d:
                billed[mk] -= f.amount
                dated[mk].add(o.id)
            if f.reconciliation_type != "refund_out":
                paid[mk] -= f.amount
                outgoing[mk].add(f.id)
            covered_dates[mk].add(o.id)
            covered_cash[mk].add(f.id)
    if billed.get("(无日期)") == 0:
        billed.pop("(无日期)", None)

    if not billed and not paid:
        return _result("refund_reconciliation", period_start, period_end, [ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="无订单退款 / 支付宝退款流水可对账 (空)",
        )], db)

    diffs: list[ReconciliationDiff] = []
    verified = set()
    for key in sorted(set(billed) | set(paid)):
        exp = billed.get(key, Decimal("0"))
        act = paid.get(key, Decimal("0"))
        diff = act - exp
        # 缺退款日期的应退聚在 "(无日期)" 桶 — 没有月份就无法与支付宝按月对账, 硬比必假差。
        # 诚实降级为提示不记异常 (2026-07-13: flip9 复位把退款额补回、但导出没给退款日期)。
        if key == "(无日期)":
            diffs.append(ReconciliationDiff(
                key=key, expected=exp, actual=act, diff=None, severity="not_available",
                message=f"(无日期): 订单应退 ¥{exp} 缺退款日期, 无法按月对账 — 补退款日期后自动纳入",
            ))
            continue
        sev = _classify(diff, base=exp)
        if (key not in uncertain and exp == act > 0 and dated[key] == covered_dates[key]
                and outgoing[key] == covered_cash[key]):
            verified.add(key)
        if key in uncertain:
            sev = "warning"
        msg = f"{key}: 订单应退 ¥{exp}, 支付宝实退 ¥{act}, 差 ¥{diff}"
        if key in verified:
            msg += f"，{len(covered_cash[key])} 笔原交易逐单核实"
        elif key in uncertain:
            msg += "，退款流出方向异常，需核实"
        elif not diff:
            msg += "，仅月合计相同，逐单仍待核"
        diffs.append(ReconciliationDiff(key=key, expected=exp, actual=act, diff=diff, severity=sev, message=msg))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="refund_reconciliation", key=key, diff_amount=diff, message=msg)
    if record_exceptions:
        db.flush()
    result = _result("refund_reconciliation", period_start, period_end, diffs, db)
    result._verified_keys = frozenset(verified)
    return result


# -------- Rule 14: 总账级勾稽 (账户余额月变动 ↔ 支付宝流水净额) --------

# U3 拍板 (2026-06): 爱群号曾混用私人支出, 流水天然不连续 → 不做流水勾稽, 只查账面自洽。
# 佳宝号 (2026-06-23): 只导了「转账红包」子集(非整账户), 流水不完整, 流水勾稽必假报 → 同样豁免, 只查账面自洽。
_LEDGER_FLOW_EXEMPT = ("爱群号", "佳宝号")


def run_ledger_check(
    db: Session, *,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    record_exceptions: bool = True,
) -> ReconciliationResult:
    """总账级勾稽: 每个账户每月两道检查。

    ① 账面自洽: 期初 + 收入 - 支出 = 期末 (account_balances 行内勾稽);
    ② 流水勾稽: 期末 - 期初 ↔ 该账户当月支付宝流水净额 (剔除期初调整行)。
       只对已导入流水的支付宝账户做; 银行卡/推广户等无流水账户只做 ①。
    任一道超阈值 = 当月有钱进出没进系统 (漏导流水 / 余额录错 / 表外收支)。
    """
    from datetime import timedelta

    from app.models.finance import ALIPAY_ACCOUNTS, AccountBalance

    rows = db.execute(select(AccountBalance)).scalars().all()
    # 上一行(同账户按年月)索引: 推广户流水滚动核对要拿上次快照当基准 (2026-07-10)
    _sorted_rows = sorted(rows, key=lambda x: (x.account_name, x.period_year, x.period_month))
    _prev_map: dict[int, AccountBalance] = {}
    _last_by_acct: dict[str, AccountBalance] = {}
    for _r in _sorted_rows:
        if _r.account_name in _last_by_acct:
            _prev_map[id(_r)] = _last_by_acct[_r.account_name]
        _last_by_acct[_r.account_name] = _r
    diffs: list[ReconciliationDiff] = []
    checked = 0
    verified_books = set()
    posted_windows = None
    for r in sorted(rows, key=lambda x: (x.account_name, x.period_year, x.period_month)):
        m_start = date(r.period_year, r.period_month, 1)
        m_next = (m_start + timedelta(days=32)).replace(day=1)
        if period_start and m_next <= period_start:
            continue
        if period_end and m_start > period_end:
            continue
        checked += 1
        key = f"{r.account_name} {r.period_year}-{r.period_month:02d}"
        # ── 推广户治本 (2026-07-10): 月度行的收入/支出从来没人维护(恒0) → 老的"期初+0-0=期末"账面自洽
        # 每月必炸、异常僵尸复发(实测 41698 挂了一周)。推广的真实收支在 promotion_flows(万相台CSV每日
        # 自动导, 充值/扣款齐全) → 改为【流水滚动核对】: 上次快照(as_of) + 窗口充值 - 窗口扣款 ≈ 本次快照。
        # 快照截图 18:00、当天扣款CSV次日才到 → 边界日天然错位, 容差 = max(¥100, 2×窗口日均扣款)。
        # 缺 as_of(旧手填行)定不了窗口 → not_available 跳过, 不硬判。
        if "推广" in (r.account_name or ""):
            from app.models.marketing import PromotionFlow
            _prev = _prev_map.get(id(r))
            _p_asof = getattr(_prev, "as_of_date", None) if _prev is not None else None
            _c_asof = getattr(r, "as_of_date", None)
            _closing = Decimal(r.closing_balance or 0)
            from app.services.promotion_statement import live_windows, posted_scope
            if posted_scope(vars(r)):
                if posted_windows is None:
                    posted_windows = live_windows(db, rows)
                window = posted_windows.get(str(_c_asof))
                if not window or window["start"]["ts"][:10] != str(_p_asof):
                    diffs.append(ReconciliationDiff(key=key, expected=None, actual=None, diff=None,
                        severity="not_available", message=f"{key}: 仅有子账户读数或记账证据不齐，保留待核"))
                    continue
                first, last = window["start"], window["end"]
                actual = Decimal(last["balance"]) / 100
                expected = Decimal(first["balance"] + sum(e["delta"] for e in window["lines"])) / 100
                diffs.append(ReconciliationDiff(key=key, expected=expected, actual=actual,
                    diff=actual-expected, severity="ok" if actual==expected else "error",
                    message=(f"{key}: 万相台记账流水 {len(window['lines'])} 笔，"
                             f"截至 {last['ts']} 原件 #{last['archive']} 余额 {actual:.2f} 元，"
                             "不采用千牛子账户读数，不作为实时可提现金额")))
                continue
            if _prev is None or _p_asof is None or _c_asof is None or _p_asof >= _c_asof:
                diffs.append(ReconciliationDiff(
                    key=key, expected=None, actual=_closing, diff=None,
                    severity="not_available",
                    message=f"{key}: 推广户走流水滚动核对, 但缺上/本次快照统计日期(as_of), 无法定窗口 — 跳过",
                ))
                continue
            _pf = db.execute(select(PromotionFlow).where(
                PromotionFlow.transaction_date > _p_asof,
                PromotionFlow.transaction_date <= _c_asof,
            )).scalars().all()
            _recharge = sum((Decimal(str(p.amount or 0)) for p in _pf if p.flow_type == "充值"), Decimal("0"))
            _spend = sum((Decimal(str(p.amount or 0)) for p in _pf if p.flow_type == "支出"), Decimal("0"))
            _base_bal = Decimal(_prev.closing_balance or 0)
            _expected = _base_bal + _recharge - _spend
            _fdiff = _closing - _expected
            _days = max((_c_asof - _p_asof).days, 1)
            _tol = max(Decimal("100"), _spend / _days * 2)
            if abs(_fdiff) <= _tol:
                diffs.append(ReconciliationDiff(
                    key=key, expected=_expected, actual=_closing, diff=_fdiff, severity="ok",
                    message=(f"{key}: 流水滚动对平 — 上次快照({_p_asof}) ¥{_base_bal} + 充值 ¥{_recharge}"
                             f" - 扣款 ¥{_spend} ≈ 本次快照({_c_asof}) ¥{_closing} (差 ¥{_fdiff}, 边界日容差内)"),
                ))
            else:
                _msg = (f"{key}: 推广流水滚不平 — 上次快照({_p_asof}) ¥{_base_bal} + 充值 ¥{_recharge}"
                        f" - 扣款 ¥{_spend} = ¥{_expected}, 但本次快照({_c_asof})记 ¥{_closing}, 差 ¥{_fdiff}"
                        f" (超容差 ¥{_tol:.0f}: 充值没导/扣款缺天/余额读错)")
                diffs.append(ReconciliationDiff(
                    key=key, expected=_expected, actual=_closing, diff=_fdiff,
                    severity=_classify(_fdiff, base=_spend + _recharge), message=_msg))
                if record_exceptions:
                    _record_exception(db, rule="ledger_check", key=key, diff_amount=_fdiff, message=_msg)
            continue
        # ── 聚合户治本 (2026-07-10, 同推广户思路): 月度行收支恒0 → 老"账面自洽"每月必炸。聚合结算账户
        # (千牛资金页, 只装微信钱)的真实明细在 order_settlements 的微信侧(source=wechat/agent, billDetail
        # 每日自动拉+导, 实测好用) → 快照滚动核对: 上次快照 + 窗口微信净额 ≈ 本次快照(实测 06-29→07-09
        # 净额 2634.00 与余额变动分毫不差)。⚠ 不能算 source=alipay 的行 —— 那是企业号支付宝分账, 钱在
        # 支付宝企业账户, 不在聚合户(混入会虚高 +3.4万)。快照 18:00 截图、边界日晚间结算会错位 →
        # 容差 = max(¥100, 两个边界日净额绝对值)。缺 as_of 定不了窗口 → not_available 跳过。
        if "聚合" in (r.account_name or ""):
            from app.models.settlement import OrderSettlement
            _prev = _prev_map.get(id(r))
            _p_asof = getattr(_prev, "as_of_date", None) if _prev is not None else None
            _c_asof = getattr(r, "as_of_date", None)
            _closing = Decimal(r.closing_balance or 0)
            if _prev is None or _p_asof is None or _c_asof is None or _p_asof >= _c_asof:
                diffs.append(ReconciliationDiff(
                    key=key, expected=None, actual=_closing, diff=None,
                    severity="not_available",
                    message=f"{key}: 聚合户走微信明细滚动核对, 但缺上/本次快照统计日期(as_of), 无法定窗口 — 跳过",
                ))
                continue
            _st = db.execute(select(OrderSettlement).where(
                OrderSettlement.source.in_(("wechat", "agent")))).scalars().all()
            def _net_of(rows_):
                return sum((Decimal(str(s.income or 0)) - Decimal(str(s.expense or 0)) for s in rows_),
                           Decimal("0"))
            _win = [s for s in _st if s.settle_time and _p_asof < s.settle_time.date() <= _c_asof]
            _net = _net_of(_win)
            _base_bal = Decimal(_prev.closing_balance or 0)
            _expected = _base_bal + _net
            _fdiff = _closing - _expected
            _edge = abs(_net_of([s for s in _st if s.settle_time
                                 and s.settle_time.date() in (_p_asof, _c_asof)]))
            _tol = max(Decimal("100"), _edge)
            if abs(_fdiff) <= _tol:
                diffs.append(ReconciliationDiff(
                    key=key, expected=_expected, actual=_closing, diff=_fdiff, severity="ok",
                    message=(f"{key}: 微信明细滚动对平 — 上次快照({_p_asof}) ¥{_base_bal} + 窗口净额 ¥{_net}"
                             f" ≈ 本次快照({_c_asof}) ¥{_closing} (差 ¥{_fdiff}, 边界日容差内)"),
                ))
            else:
                _msg = (f"{key}: 聚合微信明细滚不平 — 上次快照({_p_asof}) ¥{_base_bal} + 窗口净额 ¥{_net}"
                        f" = ¥{_expected}, 但本次快照({_c_asof})记 ¥{_closing}, 差 ¥{_fdiff}"
                        f" (超容差 ¥{_tol:.0f}: billDetail缺段/余额读错/有提现未入明细)")
                diffs.append(ReconciliationDiff(
                    key=key, expected=_expected, actual=_closing, diff=_fdiff,
                    severity=_classify(_fdiff, base=abs(_net) + _base_bal / 100), message=_msg))
                if record_exceptions:
                    _record_exception(db, rule="ledger_check", key=key, diff_amount=_fdiff, message=_msg)
            continue
        # ── 企业号/主力号治本 (2026-07-10, 同推广/聚合思路): 收支恒0 → 老①每月必炸; 老②按自然月对
        # as_of 快照也天然错位(流水T+1)。按账户特点分两档:
        # · 企业号: 流水每笔都带 balance(1300/1300) → 【流水链自洽】精确核对: 锚点余额+窗口净额 =
        #   窗口末笔余额, 漏导/重复分厘必现; 快照与链尾的差 = 未导天数+冻结, 只作提示不硬判。
        # · 主力号: 流水不带 balance(1/466)、历史锚点曾被误读企业账户污染 → 只能滚动对快照; 流水没
        #   补到快照日(个人号扫码停更)→ not_available 如实暂缓, 不拿半截流水硬判假差。
        if "余利宝" in (r.account_name or ""):
            diffs.append(ReconciliationDiff(
                key=key, expected=None, actual=r.closing_balance, diff=None,
                severity="not_available", message=f"{key}: 余利宝是独立账户，须按其自身流水核对",
            ))
            continue
        if ("企业" in (r.account_name or "")) or ("主力" in (r.account_name or "")):
            _flow_acct = "企业号" if "企业" in (r.account_name or "") else "主力号"
            _prev = _prev_map.get(id(r))
            _p_asof = getattr(_prev, "as_of_date", None) if _prev is not None else None
            _c_asof = getattr(r, "as_of_date", None)
            _closing = Decimal(r.closing_balance or 0)
            if _prev is None or _p_asof is None or _c_asof is None or _p_asof >= _c_asof:
                diffs.append(ReconciliationDiff(
                    key=key, expected=None, actual=_closing, diff=None,
                    severity="not_available",
                    message=f"{key}: 走流水滚动核对, 但缺上/本次快照统计日期(as_of)或锚点已作废 — 跳过",
                ))
                continue
            _fl = db.execute(select(AlipayFlow).where(
                AlipayFlow.account == _flow_acct,
                AlipayFlow.reconciliation_status != "opening_balance",
            )).scalars().all()
            _win = sorted((f for f in _fl if f.transaction_time
                           and _p_asof < f.transaction_time.date() <= _c_asof),
                          key=lambda f: (f.transaction_time, f.id))
            _net = sum((Decimal(str(f.amount or 0)) for f in _win), Decimal("0"))
            _last_d = max((f.transaction_time.date() for f in _win), default=None)
            if _flow_acct == "企业号":
                # 流水链自洽: 锚点(≤上次快照日的末笔)余额 + 窗口净额 = 窗口末笔余额
                _anchors = sorted((f for f in _fl if f.transaction_time and f.balance is not None
                                   and f.transaction_time.date() <= _p_asof),
                                  key=lambda f: (f.transaction_time, f.id))
                if not _anchors or not _win or any(f.balance is None for f in _win):
                    diffs.append(ReconciliationDiff(
                        key=key, expected=None, actual=_closing, diff=None,
                        severity="not_available",
                        message=f"{key}: 企业号流水链核对缺锚点/窗口流水 — 跳过",
                    ))
                    continue
                _anchor_bal = Decimal(str(_anchors[-1].balance))
                _expected_last = _anchor_bal + _net
                _actual_last = Decimal(str(_win[-1].balance))
                _fdiff = _actual_last - _expected_last
                if abs(_fdiff) <= Decimal("1"):
                    diffs.append(ReconciliationDiff(
                        key=key, expected=_expected_last, actual=_actual_last, diff=_fdiff, severity="ok",
                        message=(f"{key}: 企业号流水链自洽({len(_win)}笔全带余额, 锚点{_p_asof} ¥{_anchor_bal}"
                                 f" + 净额 ¥{_net} = 链尾 ¥{_actual_last}); 快照 ¥{_closing} 与链尾差"
                                 f" ¥{_closing - _actual_last} 归因于流水只到 {_last_d}(快照{_c_asof})+冻结, 仅提示"),
                    ))
                else:
                    _msg = (f"{key}: 企业号流水链断差 ¥{_fdiff} — 锚点({_p_asof}) ¥{_anchor_bal} + 窗口净额"
                            f" ¥{_net} = ¥{_expected_last}, 但窗口末笔({_last_d})余额 ¥{_actual_last}"
                            f" (当月流水有漏导/重复/符号错, 差额即缺口)")
                    diffs.append(ReconciliationDiff(
                        key=key, expected=_expected_last, actual=_actual_last, diff=_fdiff,
                        severity=_classify(_fdiff, base=abs(_net)), message=_msg))
                    if record_exceptions:
                        _record_exception(db, rule="ledger_check", key=key, diff_amount=_fdiff, message=_msg)
            else:
                # 主力号: 滚动对快照; 流水未覆盖到快照日 → 暂缓(个人号扫码停更是常态, 不硬判假差)
                _expected = Decimal(_prev.closing_balance or 0) + _net
                _fdiff = _closing - _expected
                if _last_d is None or _last_d < _c_asof:
                    diffs.append(ReconciliationDiff(
                        key=key, expected=_expected, actual=_closing, diff=None,
                        severity="not_available",
                        message=(f"{key}: 主力号流水只到 {_last_d or '无'}(快照{_c_asof}), 粗差 ¥{_fdiff}"
                                 f" 含未导天数进出, 暂无法定论 — 流水补齐(个人号需扫码拉账单)后自动复核"),
                    ))
                elif abs(_fdiff) <= Decimal("100"):
                    diffs.append(ReconciliationDiff(
                        key=key, expected=_expected, actual=_closing, diff=_fdiff, severity="ok",
                        message=f"{key}: 主力号流水滚动对平 — 上次快照 + 净额 ¥{_net} ≈ 快照 ¥{_closing}",
                    ))
                else:
                    _msg = (f"{key}: 主力号流水滚不平 — 上次快照({_p_asof}) ¥{Decimal(_prev.closing_balance or 0)}"
                            f" + 净额 ¥{_net} = ¥{_expected}, 但快照({_c_asof})记 ¥{_closing}, 差 ¥{_fdiff}")
                    diffs.append(ReconciliationDiff(
                        key=key, expected=_expected, actual=_closing, diff=_fdiff,
                        severity=_classify(_fdiff, base=abs(_net) + Decimal("1")), message=_msg))
                    if record_exceptions:
                        _record_exception(db, rule="ledger_check", key=key, diff_amount=_fdiff, message=_msg)
            continue
        opening = Decimal(r.opening_balance or 0)
        closing = Decimal(r.closing_balance or 0)
        income = Decimal(r.income or 0)
        expense = Decimal(r.expense or 0)

        # ① 账面自洽: 期初+收-支=期末
        book = opening + income - expense
        book_diff = closing - book
        if book_diff == 0 and all(x is not None for x in (
                r.opening_balance, r.closing_balance, r.income, r.expense)):
            verified_books.add(f"{key} 账面")
        if not _within(book_diff, base=income + expense):
            msg = (f"{key}: 账面不自洽 — 期初 ¥{opening} + 收入 ¥{income} - 支出 ¥{expense}"
                   f" = ¥{book}, 但期末记 ¥{closing}, 差 ¥{book_diff} (余额或收支有录错)")
            diffs.append(ReconciliationDiff(
                key=f"{key} 账面", expected=book, actual=closing, diff=book_diff,
                severity=_classify(book_diff, base=income + expense), message=msg,
            ))
            if record_exceptions:
                _record_exception(db, rule="ledger_check", key=f"{key} 账面",
                                  diff_amount=book_diff, message=msg)

        # ② 流水勾稽 (只对有流水的支付宝账户; 爱群号豁免)
        if r.account_name not in ALIPAY_ACCOUNTS:
            continue
        if r.account_name in _LEDGER_FLOW_EXEMPT:
            diffs.append(ReconciliationDiff(
                key=key, expected=closing - opening, actual=None, diff=None,
                severity="not_available",
                message=f"{key}: 爱群号流水不连续 (已拍板豁免), 只查账面自洽, 不做流水勾稽",
            ))
            continue
        net = Decimal(db.execute(
            select(func.coalesce(func.sum(AlipayFlow.amount), 0)).where(
                AlipayFlow.account == r.account_name,
                AlipayFlow.transaction_time >= m_start,
                AlipayFlow.transaction_time < m_next,
                # 期初调整是开账用的虚拟行, 不是当月真实进出
                AlipayFlow.reconciliation_status != "opening_balance",
            )
        ).scalar() or 0)
        delta = closing - opening
        flow_diff = net - delta
        # 容差基准用月流水规模 (而非余额变动 — 变动可能接近 0 但流水巨大)
        sev = _classify(flow_diff, base=max(abs(net), abs(delta)))
        msg = (f"{key}: 余额变动 ¥{delta} (期初 ¥{opening} → 期末 ¥{closing}),"
               f" 当月流水净额 ¥{net}, 差 ¥{flow_diff}")
        if sev != "ok":
            msg += " — 流水净额对不上余额变动: 可能漏导当月流水 / 余额快照录错 / 有表外进出"
        diffs.append(ReconciliationDiff(
            key=key, expected=delta, actual=net, diff=flow_diff, severity=sev, message=msg,
        ))
        if sev != "ok" and record_exceptions:
            _record_exception(db, rule="ledger_check", key=key, diff_amount=flow_diff, message=msg)

    if not checked:
        diffs.append(ReconciliationDiff(
            key="all", expected=None, actual=None, diff=None, severity="not_available",
            message="账户余额表 (account_balances) 在账期内无数据, 录入月度余额后自动启用总账勾稽",
        ))
    if record_exceptions:
        db.flush()
    result = _result("ledger_check", period_start, period_end, diffs, db)
    result._verified_keys = frozenset(verified_books)
    return result


# 规则注册表
RULES: dict[RuleName, callable] = {
    "factory_payment": run_factory_payment,
    # install_fee 已彻底关闭 (用户拍板 2026-06-17): 充值制不需万师傅月结对账, 且月结账单本就不导。
    # 保留 run_install_fee 函数与 RuleName 字面量, 仅从 RULES 摘除 → 面板不再出现这张卡。
    "promotion": run_promotion,
    # 「补单赔实付」已废 (用户拍板 2026-06-19): 补单=刷单, 该规则假设有产品本金对刷单是错的, 只产生假异常。
    # 保留 run_refill_compensation 函数与 Literal, 仅从 RULES 摘除 → 改用「刷单对账」run_refill_transfer。
    "refill_transfer": run_refill_transfer,
    "inventory_value": run_inventory_value,
    "logistics_fee": run_logistics_fee,
    "packing_payment": run_packing_payment,
    "revenue_alipay": run_revenue_alipay,
    "operating_expense": run_operating_expense,
    "purchase_payment": run_purchase_payment,
    "refill_commission_payout": run_refill_commission_payout,
    "refill_express_payout": run_refill_express_payout,
    "aftersales_payout": run_aftersales_payout,
    "refund_reconciliation": run_refund_reconciliation,
    "ledger_check": run_ledger_check,
}


def verified_reconciliation_key(result, key):
    """无记录、不可用、失去来源和容差内非零差额均不等于已核平。"""
    if getattr(result, "rule", None) == "refund_reconciliation":
        return key in result.verified_keys
    hits = [d for d in result.diffs if d.key == key]
    if hits:
        return all(d.severity == "ok" and d.diff == 0 and d.expected is not None
                   and d.expected == d.actual for d in hits)
    return key in getattr(result, "verified_keys", ())


def _autoclose_resolved_diffs(db: Session, results: dict) -> int:
    """只关闭本轮明确重核一致的同规则、同业务键异常。"""
    from datetime import datetime, timezone
    from app.models.exception import DataException
    now = datetime.now(timezone.utc).isoformat()
    closed = 0
    for ex in db.query(DataException).filter(
        DataException.source_table == "reconciliation",
        DataException.exception_type == "reconciliation_diff",
        DataException.status == "open",
    ).all():
        rule, _, key = (ex.source_pk or "").partition(":")
        ctx = ex.context or {}
        if (rule in results and key and ctx.get("key") == key and ctx.get("rule") == rule
                and verified_reconciliation_key(results[rule], key)):
            ex.status = "resolved"
            ex.resolved_by = ex.resolved_by or "auto"
            ex.resolved_at = ex.resolved_at or now
            ex.description = (ex.description or "") + \
                " | 同一业务键重算已核平。"
            closed += 1
    if closed:
        db.flush()
    return closed


def run_all(db: Session, **kwargs) -> dict[RuleName, ReconciliationResult]:
    load_thresholds(db)   # 阈值可配 (对账建议 9)
    # 全量重算 = 调用方未限定账期 → 才能安全自动关已对平的旧异常 (窄账期重算只覆盖部分月, 不可关其它月)
    full_rerun = not (kwargs.get("period_start") or kwargs.get("period_end"))
    # 财务起始线: 未显式传账期时默认从 2026-01-01 起 (2025 不导入, 用户拍板)
    if not kwargs.get("period_start"):
        kwargs["period_start"] = _finance_start(db)
    results = {name: fn(db, **kwargs) for name, fn in RULES.items()}
    if kwargs.get("record_exceptions", True):
        # 治本: 全量重算后把差异已消失的 open reconciliation_diff 自动销账 (修好自愈, 不再僵尸/关了又冒)
        if full_rerun:
            _autoclose_resolved_diffs(db, results)
        # 异常池同步时间 (对账建议 9/审计): 记录最近一次"写异常"的对账时间
        try:
            from datetime import datetime, timezone

            from app.services import settings_service
            settings_service.set_value(db, "recon_exceptions_synced_at",
                                       datetime.now(timezone.utc).isoformat())
        except Exception:  # pragma: no cover
            pass
    return results


# ---------------------------------------------------------------------------
# 对账准确月份指标 (用户拍板 2026-06-15): 一眼看哪几个月财务"真核准"
# (收款/余额/对账/售后/工厂全齐、无 open 财务异常)
# ---------------------------------------------------------------------------
_FIN_RECON_EXC = ("order_missing_alipay", "alipay_balance_gap", "reconciliation_diff",
                  "alipay_flow_no_missing", "factory_recon_incomplete", "alipay_duplicate_flow")


def _exc_month(db: Session, exc) -> Optional[str]:
    """异常归到哪个月: 流水类按流水时间, 订单/售后类按订单日期, 其它取 context.month。"""
    st = exc.source_table
    if st == "alipay_flows":
        f = db.get(AlipayFlow, int(exc.source_pk)) if (exc.source_pk or "").isdigit() else None
        return f.transaction_time.strftime("%Y-%m") if (f and f.transaction_time) else None
    if st in ("orders", "after_sales"):
        o = None
        if st == "orders" and (exc.source_pk or "").isdigit():
            o = db.get(Order, int(exc.source_pk))
        if o is None:
            o = db.execute(select(Order).where(Order.order_no == exc.source_pk)).scalars().first()
        return o.order_date.strftime("%Y-%m") if (o and o.order_date) else None
    return (exc.context or {}).get("month")


def reconciliation_accuracy_by_month(db: Session) -> list[dict]:
    """按月给"对账准确度": 该月有订单且无任何 open 财务对账异常(收款/余额/对账/售后/工厂)→ 已核准。
    财务起始线(2026-01)之前不计。用户拍板 2026-06-15: 一眼看哪几个月财务是真准的。"""
    from collections import defaultdict

    from app.models.exception import DataException
    start = _finance_start(db)
    start_m = start.strftime("%Y-%m") if start else "2026-01"
    months: dict = defaultdict(lambda: {"orders": 0, "open_issues": 0, "by_type": defaultdict(int)})
    for (od,) in db.execute(select(Order.order_date).where(Order.order_date.isnot(None))).all():
        if od:
            months[od.strftime("%Y-%m")]["orders"] += 1
    for e in db.execute(select(DataException).where(
            DataException.status == "open",
            DataException.exception_type.in_(_FIN_RECON_EXC))).scalars().all():
        m = _exc_month(db, e)
        if m:
            months[m]["open_issues"] += 1
            months[m]["by_type"][e.exception_type] += 1
    out: list[dict] = []
    for m in sorted(months):
        if m < start_m:
            continue
        d = months[m]
        out.append({
            "month": m, "orders": d["orders"], "open_issues": d["open_issues"],
            "accurate": d["orders"] > 0 and d["open_issues"] == 0,
            "by_type": dict(d["by_type"]),
        })
    return out
