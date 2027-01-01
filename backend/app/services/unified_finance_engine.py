"""Pure, deterministic unified-finance calculation. No IO or legacy recalculation.

``calculate(snapshot)`` accepts versioned ``normalized`` facts: orders, refunds,
components, fixed_expenses, accounts, cash_events, payments, allocations,
budgets and gaps. Money is integer fen (never bool/float); missing money stays
unknown. Actual costs and payment evidence are separate. A cost component has
positive quantity, estimate/conservative cents and actual events identifying
half-open [start, start+quantity) coverage. Identical coverage can accumulate;
partially overlapping coverage is an error. Only final coverage releases its
estimate. Refunds do not erase incurred costs. Cash never creates a second cost.

The immutable result includes formula_rows and formula_inputs so a spreadsheet
can independently calculate from original amounts, rather than copy net profit.
All cents and intermediate arithmetic must stay within exact JS integer range.
This module validates candidates; it never publishes or changes an old ledger.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import defaultdict
from datetime import date
from typing import Any


from app.services.unified_finance_calculation_center import VERSION as FORMULA_VERSION
MAX_EXACT_INTEGER = (1 << 53) - 1
DATASETS = ("orders", "refunds", "receivables", "components", "fixed_expenses", "accounts",
            "cash_events", "payments", "allocations", "budgets", "gaps")


def digest(value: Any) -> str:
    from app.services.unified_finance_hash import canonical_digest
    return canonical_digest(value)


def integer(value: Any, *, minimum: int | None = None) -> int:
    if type(value) is not int or abs(value) > MAX_EXACT_INTEGER:
        raise ValueError("金额和数量必须是小于 2^53 的整数，不能是浮点数或确认标记")
    if minimum is not None and value < minimum:
        raise ValueError(f"数值不得小于 {minimum}")
    return value


def half_up_ratio(numerator: int, denominator: int) -> int:
    """Integer ROUND_HALF_UP, including negative values, without binary float."""
    integer(numerator)
    integer(denominator, minimum=1)
    quotient, remainder = divmod(abs(numerator), denominator)
    result = quotient + int(remainder * 2 >= denominator)
    return integer(result if numerator >= 0 else -result)


def _month(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}", value):
        raise ValueError("费用月份必须是 YYYY-MM")
    date.fromisoformat(value + "-01")
    return value


def _day(value: Any) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期必须是 YYYY-MM-DD")
    return value


def _id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少稳定事实标识")
    return value


def _evidence(value: Any):
    if not ((isinstance(value, str) and value.strip()) or (isinstance(value, dict) and value)):
        raise ValueError("实际费用缺少凭证依据")
    return value


def _months(first: str, last: str) -> list[str]:
    _month(first)
    _month(last)
    if first > last:
        raise ValueError("分摊结束月份早于开始月份")
    year, month = map(int, first.split("-"))
    result = []
    while f"{year:04d}-{month:02d}" <= last:
        result.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return result


class _Calculation:
    def __init__(self, snapshot: dict):
        self.snapshot = snapshot
        self.errors: list[dict] = []
        self._issue_occurrences: dict[str, int] = defaultdict(int)
        self.checks: list[dict] = []
        self.formula_rows: list[dict] = []
        self.incomplete = False
        self.settlement_incomplete = False
        self.invalid_components: set[str] = set()
        self.actual_owners: dict[str, str] = {}
        self.normalized = snapshot.get("normalized", {})
        if not isinstance(self.normalized, dict):
            self.normalized = {}
            self.error("invalid_normalized", "normalized", "财务事实集合格式错误", incomplete=True)
        self.facts = {name: self.unique(self.normalized.get(name, []), name) for name in DATASETS}

    def error(self, code: str, identity: str, message: str, *, incomplete=False,
              action="核对原始凭证和精确归属后重新试算", blocking=True, **details):
        row = dict(code=code, source_id=identity, message=message, action=action,
                   blocking=blocking, **details)
        # The position in the whole error list changes on unrelated imports.
        # Keep prior positional IDs in history. The new namespace prevents
        # attaching a historical note to a different occurrence by accident.
        key = f"{code}:{identity}:case"
        row["id"] = f"{key}:{self._issue_occurrences[key]}"
        self._issue_occurrences[key] += 1
        self.errors.append(row)
        self.incomplete |= incomplete

    def unique(self, rows: Any, dataset: str) -> list[dict]:
        if not isinstance(rows, list):
            self.error("invalid_dataset", dataset, "事实集合必须是数组", incomplete=True)
            return []
        indexed: dict[str, dict] = {}
        conflicts = set()
        for index, row in enumerate(rows):
            try:
                if not isinstance(row, dict):
                    raise ValueError("事实必须是对象")
                identity = _id(row.get("id"))
                if identity in indexed and indexed[identity] != row:
                    conflicts.add(identity)
                    self.error("conflicting_identity", f"{dataset}:{identity}",
                               "同一事实标识有不同内容，不能任选一条", incomplete=True)
                else:
                    indexed[identity] = row
            except ValueError as exc:
                self.error("invalid_fact", f"{dataset}:{index}", str(exc), incomplete=True)
        return [indexed[key] for key in sorted(indexed) if key not in conflicts]

    def total(self, values) -> int | None:
        values = list(values)
        if any(value is None for value in values):
            return None
        try:
            return integer(sum(values))
        except ValueError:
            self.error("unsafe_integer_total", "totals", "汇总超出精确整数范围", incomplete=True)
            return None

    def fixed_components(self) -> list[dict]:
        result = []
        for item in self.facts["fixed_expenses"]:
            identity = item["id"]
            try:
                cycle = _months(item.get("start_month"), item.get("end_month"))
                amount = integer(item.get("amount_cents"), minimum=0)
                frequency = item.get("frequency")
                if frequency not in ("monthly", "total"):
                    raise ValueError("固定费用必须明确按月金额或完整周期总额")
                divisor = len(cycle) if frequency == "total" else 1
                base, tail = divmod(amount, divisor)
                active_from = _month(item.get('active_from_month', cycle[0]))
                active_until = _month(item.get('active_until_month', cycle[-1]))
                if active_from > active_until:
                    raise ValueError('固定费用生效结束月份早于开始月份')
                for index, month in enumerate(cycle):
                    if month > self.snapshot['as_of'][:7] or not active_from <= month <= active_until:
                        continue
                    last = index == len(cycle) - 1
                    result.append({"id": f"fixed:{identity}:{month}", "order_id": None,
                                   "month": month, "category": item.get("category"),
                                   "quantity": 1, "estimate_cents": base + (tail if last else 0),
                                   "actuals": [], "fixed_source_id": identity,
                                   "estimate_numerator": amount, "estimate_denominator": divisor,
                                   "estimate_is_last": last, "frequency": frequency})
            except (ValueError, TypeError) as exc:
                self.error("invalid_fixed_expense", identity, str(exc), incomplete=True)
        return result

    def component(self, item: dict, order_ids: set[str]) -> dict:
        identity = item["id"]
        output = {"id": identity, "order_id": item.get("order_id"), "month": item.get("month"),
                  "category": item.get("category"), "estimate_cents": None,
                  "fixed_source_id": item.get("fixed_source_id"),
                  "actual_cents": None, "reserve_cents": None, "cost_cents": None,
                  "paid_cents": 0, "outstanding_cents": None, "all_confirmed": False}
        try:
            _month(item.get("month"))
            if item.get("order_id") is not None and item["order_id"] not in order_ids:
                raise ValueError("成本关联订单不存在")
            if not isinstance(item.get("category"), str) or not item["category"].strip():
                raise ValueError("成本分类未确认")
            quantity = integer(item.get("quantity"), minimum=1)
            source_basis = item.get("source_basis")
            source_basis = source_basis if isinstance(source_basis, dict) else {}
            bases = [integer(item[key], minimum=0) for key in ("estimate_cents", "conservative_cents")
                     if item.get(key) is not None]
            estimate = max(bases) if bases else None
            output["estimate_cents"] = estimate
            groups: dict[tuple[int, int], list] = defaultdict(list)
            error_count = len(self.errors)
            for actual in self.unique(item.get("actuals", []), f"actuals:{identity}"):
                actual_id = actual["id"]
                owner = self.actual_owners.get(actual_id)
                if owner is not None and owner != identity:
                    self.invalid_components.update((owner, identity))
                    raise ValueError("同一实际费用凭证被多个成本项重复使用")
                self.actual_owners[actual_id] = identity
                start = integer(actual.get("start"), minimum=0)
                count = integer(actual.get("quantity"), minimum=1)
                end = integer(start + count)
                if end > quantity:
                    raise ValueError("实账覆盖数量超过费用组件数量")
                integer(actual.get("amount_cents"), minimum=0)
                if type(actual.get("final")) is not bool:
                    raise ValueError("实际费用必须明确本覆盖范围是否结清")
                _evidence(actual.get("evidence"))
                groups[(start, end)].append(actual)
            if len(self.errors) != error_count:
                raise ValueError("实际费用事件身份有冲突或缺失")
            intervals = sorted(groups)
            for previous, current in zip(intervals, intervals[1:]):
                if current[0] < previous[1]:
                    raise ValueError("不同实际费用覆盖范围部分重叠，须拆清后核算")
            spans = []
            cursor = 0
            for start, end in intervals:
                if start > cursor:
                    spans.append((cursor, start, []))
                spans.append((start, end, groups[(start, end)]))
                cursor = end
            if cursor < quantity:
                spans.append((cursor, quantity, []))
            rows = []
            for start, end, events in spans:
                actual = integer(sum(event["amount_cents"] for event in events), minimum=0)
                final = any(event["final"] for event in events)
                if estimate is None:
                    part_estimate = None
                else:
                    base, remainder = divmod(estimate, quantity)
                    part_estimate = integer(base * (end - start) + min(end, remainder) - min(start, remainder))
                cost = actual if final else (None if part_estimate is None else max(part_estimate, actual))
                row = {"id": f"{identity}:coverage:{start}:{end}", "component_id": identity,
                       "order_id": item.get("order_id"), "month": item["month"], "category": item["category"],
                       "start": start, "quantity": end - start, "estimate_quantity": quantity,
                       "estimate_total_cents": estimate, "estimate_cents": part_estimate,
                       "source_estimate_cents": item.get("estimate_cents"),
                       "source_conservative_cents": item.get("conservative_cents"),
                       "price_formula_id": source_basis.get("estimate_formula_id"),
                       "price_formula_applies": bool(source_basis.get("estimate_formula_id")),
                       "actual_cents": actual, "actual_ids": [event["id"] for event in events],
                       "actual_amounts_cents": [event["amount_cents"] for event in events],
                       "final": final, "cost_cents": cost,
                       "estimate_numerator": item.get("estimate_numerator", estimate),
                       "estimate_denominator": item.get("estimate_denominator", quantity),
                       "estimate_is_last": item.get("estimate_is_last", False),
                       "fixed_source_id": item.get("fixed_source_id"),
                       "estimate_formula": (
                           "ROUNDDOWN(estimate_numerator/estimate_denominator,0)+IF(estimate_is_last,MOD(estimate_numerator,estimate_denominator),0)"
                           if item.get("fixed_source_id") else
                           "ROUNDDOWN(estimate_total_cents/estimate_quantity,0)*quantity+MAX(0,MIN(start+quantity,MOD(estimate_total_cents,estimate_quantity))-MIN(start,MOD(estimate_total_cents,estimate_quantity)))"),
                       "actual_formula": "SUM(actual_amounts_cents)",
                       "cost_formula": "IF(final,actual_cents,MAX(estimate_cents,actual_cents))"}
                if source_basis.get("fee_operands"):
                    row["fee_operands"] = copy.deepcopy(source_basis["fee_operands"])
                if source_basis.get("card_refund"):
                    row["card_refund"] = copy.deepcopy(source_basis["card_refund"])
                if source_basis.get("installation_original"):
                    row["installation_original"] = copy.deepcopy(source_basis["installation_original"])
                if source_basis.get("review"):
                    row["cost_review"] = copy.deepcopy(source_basis["review"])
                if item.get("budget_formula"):
                    row.update(copy.deepcopy(item["budget_formula"]))
                rows.append(row)
            self.formula_rows.extend(rows)
            output["quantity"] = quantity
            output["actual_cents"] = integer(sum(row["actual_cents"] for row in rows))
            output["cost_cents"] = self.total(row["cost_cents"] for row in rows)
            output["reserve_cents"] = (None if output["cost_cents"] is None else
                                         output["cost_cents"] - output["actual_cents"])
            output["outstanding_cents"] = output["cost_cents"]
            output["all_confirmed"] = all(row["final"] for row in rows)
            if output["cost_cents"] is None:
                self.error("missing_estimate", identity, "未结清范围缺少预估和有依据的保守金额，不能按零", incomplete=True,
                           action="补齐该范围报价、合同或其他有依据的保守金额", component_id=identity)
        except (ValueError, TypeError) as exc:
            self.error("invalid_component", identity, str(exc), incomplete=True, component_id=identity)
        return output

    def cash(self) -> tuple[list[dict], dict[str, dict]]:
        cash_events = {}
        account_ids = {row["id"] for row in self.facts["accounts"]}
        for item in self.facts["cash_events"]:
            try:
                _day(item.get("date"))
                integer(item.get("amount_cents"))
                _id(item.get("account_id"))
                if not isinstance(item.get("kind"), str) or not item["kind"]:
                    raise ValueError("资金流水性质缺失")
                if item["date"] > self.snapshot["as_of"]:
                    raise ValueError("资金流水晚于试算截止日")
                cash_events[item["id"]] = copy.deepcopy(item)
            except (ValueError, TypeError) as exc:
                self.error("invalid_cash_event", item["id"], str(exc), incomplete=True)
        missing_accounts = sorted({event["account_id"] for event in cash_events.values()} - account_ids)
        for identity in missing_accounts:
            self.error("missing_account_snapshot", identity, "资金流水已保留，但该账户缺少余额快照",
                       action="补齐同一截止日的账户余额和可用金额")
        transfers = defaultdict(list)
        for event in cash_events.values():
            if event["kind"] == "internal_transfer":
                if not event.get("transfer_id"):
                    name = str(event.get("name") or "")
                    if "余利宝" in name or "余额宝" in name:
                        action = "按申购或赎回单号核对理财账户；本金不计收支，收益另核"
                    elif event.get("source_category")=="refill_transfer":
                        action = "核对代付去向与原订单；没有本方另一账户凭证时不能视作已划平"
                    else:
                        action = "查对应账户同一转账号、方向及本金；手续费单列"
                    self.error("unpaired_transfer", event["id"], "内部转账缺少两端配对身份",
                               month=event["date"][:7], action=action, pending_cents=abs(event["amount_cents"]))
                else:
                    transfers[event["transfer_id"]].append(event)
        for identity, events in sorted(transfers.items()):
            amount = self.total(event["amount_cents"] for event in events)
            okay = (amount == 0 and len({event["account_id"] for event in events}) >= 2
                    and any(event["amount_cents"] > 0 for event in events)
                    and any(event["amount_cents"] < 0 for event in events))
            self.checks.append({"id": f"transfer:{identity}", "code": "internal_transfer_balanced",
                                "passed": okay, "difference_cents": amount})
            if not okay:
                self.error("unpaired_transfer", identity, "内部转账本金两端未配平；不得把差额当手续费")
        accounts = []
        for item in self.facts["accounts"]:
            output = {"id": item["id"], "kind": item.get("kind"), "as_of": item.get("as_of"),
                      "name":item.get('name') or item['id'], "source_id":item.get('source_id'),
                      "balance_cents": None, "available_cents": None, "rollforward_cents": None,
                      "rollforward_difference_cents": None}
            try:
                if item.get('as_of') is not None:
                    _day(item['as_of'])
                if item.get('as_of') is not None and item["as_of"] > self.snapshot["as_of"]:
                    raise ValueError("余额快照晚于试算截止日")
                if item.get("kind") not in ("cash", "restricted", "investment"):
                    raise ValueError("账户资产种类未明确")
                output["balance_cents"] = integer(item.get("balance_cents"))
                available = item.get("available_cents")
                output["available_cents"] = None if available is None else integer(available)
                output["stale"] = item["as_of"] != self.snapshot["as_of"]
                output["availability_known"] = available is not None
                if item.get('as_of') is None:
                    output['available_cents'] = None
                    output['availability_known'] = False
                    self.error('balance_cutoff_unknown',item['id'],'原余额保留，截止日期未登记；不计为今日可用现金')
                if output["stale"]:
                    self.error("stale_account_balance", item["id"], "账户余额日期早于截止日，不能当实时现钱",
                               action="取得截止日余额和期间流水")
                if available is None:
                    self.error("unknown_available_cash", item["id"], "账户可用余额未确认",
                               action="核对账户可用、冻结和理财余额")
                if item.get('as_of') is not None and ("opening_cents" in item or "opening_date" in item):
                    opening = integer(item.get("opening_cents"))
                    opening_date = _day(item.get("opening_date"))
                    if opening_date > item["as_of"]:
                        raise ValueError("期初日期晚于余额日期")
                    movements = [event["amount_cents"] for event in cash_events.values()
                                 if event["account_id"] == item["id"] and opening_date < event["date"] <= item["as_of"]]
                    rollforward = integer(opening + sum(movements))
                    difference = integer(output["balance_cents"] - rollforward)
                    output.update(rollforward_cents=rollforward, rollforward_difference_cents=difference)
                    self.checks.append({"id": f"account:{item['id']}", "code": "account_rollforward",
                                        "passed": difference == 0, "difference_cents": difference})
                    if difference:
                        self.error("account_rollforward_difference", item["id"], "期初加实际收支与账户余额不一致",
                                   difference_cents=difference)
            except (ValueError, TypeError) as exc:
                self.error("invalid_account", item["id"], str(exc), incomplete=True)
            accounts.append(output)
        accounts.extend({"id": identity, "kind": "unknown", "as_of": None, "balance_cents": None,
                         "available_cents": None, "rollforward_cents": None,
                         "rollforward_difference_cents": None, "stale": True,
                         "availability_known": False} for identity in missing_accounts)
        return accounts, cash_events

    def receivables(self, orders: dict[str, dict]) -> list[dict]:
        """Net customer receipts are independent from booked gross sales.

        expected_cents, if supplied, is original gross and must agree with the
        order. received_cents is evidenced NET cash received, after real cash
        refunds. Full refunds can never create a new receivable. Overcollection
        is an explicit refund liability, never negative receivables.
        """
        result = []
        by_order = defaultdict(list)
        for item in self.facts["receivables"]:
            try:
                by_order[_id(item.get("order_id"))].append(item)
            except ValueError as exc:
                self.error("invalid_receivable_identity", item["id"], str(exc))
        for order_id in sorted(set(orders) | set(by_order), key=str):
            items = by_order.get(order_id, [])
            order = orders.get(order_id)
            if order is None:
                self.error("unknown_receivable_order", str(order_id), "应收关联订单不存在")
                continue
            item = items[0] if len(items) == 1 else {}
            net = order["revenue_cents"]
            output = {"id": item.get("id", f"receivable:{order_id}"), "order_id": order_id,
                      "month": order["month"], "gross_cents": order["gross_cents"],
                      "refund_cents": order["refund_cents"], "expected_cents": net,
                      "received_cents": None, "receivable_cents": 0 if net == 0 else None,
                      "refund_due_cents": None, "settlement_fee_cents": None,
                      "settlement_allocations": copy.deepcopy(item.get("settlement_allocations", [])),
                      "evidence": item.get("evidence"),
                      "expected_date": item.get("expected_date")}
            try:
                if len(items) > 1:
                    raise ValueError("同一订单存在多个应收总额，不能重复累加")
                if net is None:
                    raise ValueError("订单净收入尚未核清，不能生成确定应收")
                if item.get("expected_cents") is not None and integer(item["expected_cents"], minimum=0) != order["gross_cents"]:
                    raise ValueError("应收原始总额与同订单收入不一致")
                received = item.get("received_cents")
                fee = item.get("settlement_fee_cents")
                if fee is not None:
                    fee = integer(fee, minimum=0)
                    if fee > order["gross_cents"]:
                        raise ValueError("结算已扣费用超过原订单收入，须逐项核对")
                    _evidence(item.get("evidence"))
                    output["settlement_fee_cents"] = fee
                if received is None:
                    self.error("missing_receipt_evidence", order_id, "订单净到账未核实，不能将实付字段当已收现金",
                               action="用平台结算明细与实际入账按订单配对")
                else:
                    # A fully refunded order can retain real platform fees,
                    # making its evidenced net settlement negative.
                    received = integer(received)
                    _evidence(item.get("evidence"))
                    advance = integer(item.get("coupon_debit_cents", 0), minimum=0) - integer(item.get("coupon_credit_cents", 0), minimum=0)
                    if advance and (not item.get("coupon_sources") or not set(item["coupon_sources"]).issubset(item["evidence"]["source_ids"])):
                        raise ValueError("消费券与结算凭据不符")
                    if advance:
                        output["coupon_clearing_cents"] = advance
                    output.update(received_cents=received,
                                  receivable_cents=(0 if net == 0 else None) if fee is None else max(net-received-fee-advance, 0),
                                  refund_due_cents=None if fee is None else max(received+fee+advance-net, 0))
                if fee is None:
                    self.error("missing_settlement_fee_evidence", order_id, "平台分账是否已经扣费未核实，不能将净到账差额直接当待收",
                               action="用订单结算明细核对收入、退款、平台扣费和净到账")
                if item.get("expected_date") is not None:
                    _day(item["expected_date"])
            except (ValueError, TypeError) as exc:
                output.update(received_cents=None, receivable_cents=0 if net == 0 else None, refund_due_cents=None)
                self.error("invalid_receivable", order_id, str(exc))
            result.append(output)
        return result

    def budgets(self, cash_events: dict[str, dict], claimed: dict[str, str], order_ids: set[str]):
        budgets, components = [], []
        for item in self.facts["budgets"]:
            identity = item["id"]
            output = {"id": identity, "month": item.get("month"), "funded_cents": None,
                      "used_cents": None, "refunded_cents": None, "asset_cents": None,
                      "reserve_cents": None, "cost_cents": None, "future_cash_reserve_cents": 0}
            try:
                _month(item.get("month"))
                if item.get("order_id") is not None and item["order_id"] not in order_ids:
                    raise ValueError("红包预算关联订单不存在")
                category = _id(item.get("category"))
                selected = []
                totals = []
                for field, sign in (("fund_cash_event_ids", -1), ("refund_cash_event_ids", 1)):
                    refs = item.get(field, [])
                    if not isinstance(refs, list) or len(refs) != len(set(refs)):
                        raise ValueError("预算资金流水身份重复或格式错误")
                    values = []
                    for event_id in refs:
                        event = cash_events.get(event_id)
                        if event is None or event["amount_cents"] * sign <= 0 or event["kind"] == "internal_transfer":
                            raise ValueError("预算付款或退款缺少方向正确的实际资金流水")
                        if event_id in claimed or event_id in selected:
                            raise ValueError("同一资金流水已被其他预算或付款占用")
                        selected.append(event_id)
                        values.append(event["amount_cents"] * sign)
                    totals.append(integer(sum(values)))
                funded, refunded = totals
                before = len(self.errors)
                uses = self.unique(item.get("uses", []), f"budget_uses:{identity}")
                if len(self.errors) != before:
                    raise ValueError("红包实际发放事件身份冲突")
                for use in uses:
                    _month(use.get("month"))
                    integer(use.get("amount_cents"), minimum=0)
                    _evidence(use.get("evidence"))
                used = integer(sum(use["amount_cents"] for use in uses))
                remaining = integer(funded - refunded - used)
                if remaining < 0:
                    raise ValueError("红包已用加退回超过已扣预算")
                for event_id in selected:
                    claimed[event_id] = f"budget:{identity}"
                output.update(funded_cents=funded, used_cents=used, refunded_cents=refunded,
                              asset_cents=remaining, reserve_cents=remaining, cost_cents=funded-refunded)
                for use in uses:
                    component_id = f"budget:{identity}:use:{use['id']}"
                    components.append({"id": component_id, "order_id": item.get("order_id"),
                                       "month": use["month"], "category": category, "quantity": 1,
                                       "estimate_cents": use["amount_cents"], "actuals": [{
                                           "id": f"budget-use:{use['id']}", "start": 0, "quantity": 1,
                                           "amount_cents": use["amount_cents"], "final": True,
                                           "evidence": use["evidence"]}], "prepaid_budget": True,
                                       "budget_formula": {"budget_id": identity, "budget_use_id": use["id"]}})
                components.append({"id": f"budget:{identity}:reserve", "order_id": item.get("order_id"),
                                   "month": item["month"], "category": category, "quantity": 1,
                                   "estimate_cents": remaining, "actuals": [], "prepaid_budget": True,
                                   "budget_formula": {"budget_id": identity,
                                       "fund_cash_event_ids": item.get("fund_cash_event_ids", []),
                                       "refund_cash_event_ids": item.get("refund_cash_event_ids", []),
                                       "budget_use_ids": [use["id"] for use in uses],
                                       "fund_amounts_cents": [-cash_events[key]["amount_cents"] for key in item.get("fund_cash_event_ids", [])],
                                       "refund_amounts_cents": [cash_events[key]["amount_cents"] for key in item.get("refund_cash_event_ids", [])],
                                       "use_amounts_cents": [use["amount_cents"] for use in uses],
                                       "estimate_formula": "SUM(fund_amounts_cents)-SUM(refund_amounts_cents)-SUM(use_amounts_cents)"}})
            except (ValueError, TypeError, KeyError) as exc:
                self.error("invalid_budget", identity, str(exc), incomplete=True)
            budgets.append(output)
        return budgets, components

    def settle(self, components: dict[str, dict], cash_events: dict[str, dict], claimed: dict[str, str], receivables: list[dict]):
        payments = {}
        invalid = False
        settlement_allocations = []
        for receivable in receivables:
            fee = receivable["settlement_fee_cents"]
            refs = receivable["settlement_allocations"]
            if fee is None:
                continue
            try:
                before = len(self.errors)
                refs = self.unique(refs, f"settlement_allocations:{receivable['id']}")
                if len(self.errors) != before:
                    raise ValueError("平台代扣核销身份有冲突")
                if sum(integer(ref.get("amount_cents"), minimum=1) for ref in refs) != fee:
                    raise ValueError("平台实证扣费须全部对应具体费用义务，不能在未来现金里再扣一次")
                payment_id = f"settlement:{receivable['id']}"
                for ref in refs:
                    _evidence(ref.get("evidence"))
                    component = components.get(ref.get("component_id"))
                    if component is None or component["order_id"] != receivable["order_id"]:
                        raise ValueError("平台扣费核销必须关联同订单的实际费用组件")
                    settlement_allocations.append({**ref, "payment_id": payment_id})
                if fee:
                    payments[payment_id] = {"id": payment_id, "kind": "settlement_withholding",
                                            "paid_cents": fee, "refunded_cents": 0, "available_cents": fee,
                                            "allocated_cents": 0, "unallocated_cents": fee}
            except (ValueError, TypeError) as exc:
                invalid = True
                self.error("invalid_settlement_allocation", receivable["id"], str(exc))
        for item in self.facts["payments"]:
            try:
                if item["id"] in payments:
                    raise ValueError("付款标识与平台代扣结算凭证冲突")
                outgoing = cash_events.get(item.get("cash_event_id"))
                if outgoing is None or outgoing["amount_cents"] >= 0 or outgoing["kind"] == "internal_transfer":
                    raise ValueError("核销付款必须关联真实对外支出流水")
                refs = [item["cash_event_id"]] + item.get("refund_cash_event_ids", [])
                if len(refs) != len(set(refs)) or any(ref in claimed for ref in refs):
                    raise ValueError("付款或退款资金流水已被重复占用")
                refunds = 0
                for ref in refs[1:]:
                    refund = cash_events.get(ref)
                    if refund is None or refund["amount_cents"] <= 0 or refund["kind"] == "internal_transfer":
                        raise ValueError("退款核销缺少方向正确的实际资金流水")
                    refunds = integer(refunds + refund["amount_cents"])
                from app.services.unified_finance_historical_expenses import other_store_cents
                external = other_store_cents(outgoing)
                if external and refunds:
                    raise ValueError("混合付款有退款，须先核实归属")
                available = integer(-outgoing["amount_cents"] - refunds - external, minimum=0)
                payments[item["id"]] = {"id": item["id"], "paid_cents": -outgoing["amount_cents"],
                                         "refunded_cents": refunds, "available_cents": available,
                                         "allocated_cents": 0, "unallocated_cents": available}
                if external:
                    payments[item["id"]]["other_store_cents"] = external
                for ref in refs:
                    claimed[ref] = f"payment:{item['id']}"
            except (ValueError, TypeError, KeyError) as exc:
                self.error("invalid_payment", item["id"], str(exc))
        allocations = {}
        reversed_amounts = defaultdict(int)
        before = len(self.errors)
        allocation_facts = self.unique(self.facts["allocations"] + settlement_allocations, "all_allocations")
        if len(self.errors) != before:
            invalid = True
        for item in sorted(allocation_facts, key=lambda row: (bool(row.get("reverses_id")), row["id"])):
            try:
                payment_id, component_id = item.get("payment_id"), item.get("component_id")
                if payment_id not in payments or component_id not in components:
                    raise ValueError("核销关联付款或费用组件不存在")
                if components[component_id].get("prepaid_budget"):
                    raise ValueError("已经扣款的红包预算不能再次付款核销")
                amount = integer(item.get("amount_cents"))
                if amount == 0:
                    raise ValueError("核销金额不能为零")
                original_id = item.get("reverses_id")
                if amount < 0:
                    original = allocations.get(original_id)
                    if (original is None or original["amount_cents"] <= 0 or
                            original["payment_id"] != payment_id or original["component_id"] != component_id):
                        raise ValueError("反向核销必须精确关联同付款同费用的原核销")
                    reversed_amounts[original_id] -= amount
                    if reversed_amounts[original_id] > original["amount_cents"]:
                        raise ValueError("累计反向核销超过原核销金额")
                elif original_id:
                    raise ValueError("正向核销不能填写反向关联")
                allocations[item["id"]] = item
            except (ValueError, TypeError) as exc:
                invalid = True
                self.error("invalid_allocation", item["id"], str(exc))
        by_payment, by_component = defaultdict(int), defaultdict(int)
        for allocation in allocations.values():
            by_payment[allocation["payment_id"]] += allocation["amount_cents"]
            by_component[allocation["component_id"]] += allocation["amount_cents"]
        for identity, amount in by_payment.items():
            if not 0 <= amount <= payments[identity]["available_cents"]:
                invalid = True
                self.error("payment_overallocated", identity, "核销额超过扣除退款后的可分配付款")
        for identity, amount in by_component.items():
            obligation = components[identity]["cost_cents"]
            if obligation is None or not 0 <= amount <= obligation:
                invalid = True
                self.error("component_overallocated", identity, "核销额超过已确认义务或义务金额未知")
        # Already funded budget assets never become a second future cash
        # payment, even if an unrelated allocation is malformed.
        for component in components.values():
            if component.get("prepaid_budget"):
                component["paid_cents"] = component["cost_cents"]
                component["outstanding_cents"] = 0
        if invalid:
            self.settlement_incomplete = True
            # Do not silently select a convenient valid subset of a broken ledger.
            for component in components.values():
                if not component.get("prepaid_budget"):
                    component["paid_cents"] = None
                    component["outstanding_cents"] = None
            for payment in payments.values():
                payment["allocated_cents"] = None
                payment["unallocated_cents"] = None
        else:
            for identity, component in components.items():
                if component.get("prepaid_budget"):
                    component["paid_cents"] = component["cost_cents"]
                    component["outstanding_cents"] = 0
                else:
                    component["paid_cents"] = by_component[identity]
                    component["outstanding_cents"] = (None if component["cost_cents"] is None else
                                                         component["cost_cents"] - by_component[identity])
            for identity, payment in payments.items():
                payment["allocated_cents"] = by_payment[identity]
                payment["unallocated_cents"] = payment["available_cents"] - by_payment[identity]
        return list(payments.values())

    def run(self) -> dict:
        for name in ("batch_id", "source_version", "formula_version"):
            if not self.snapshot.get(name):
                self.error("missing_version", name, "缺少批次或来源/公式版本，不能发布")
        try:
            _day(self.snapshot.get("as_of"))
        except (ValueError, TypeError):
            self.error("invalid_as_of", "as_of", "试算截止日无效", incomplete=True)
            return self.finish({}, {})
        months = self.snapshot.get("months")
        if not isinstance(months, list):
            self.error("invalid_months", "months", "试算月份必须是数组", incomplete=True)
            months = []
        selected_months = set()
        for month in months:
            try:
                selected_months.add(_month(month))
            except (ValueError, TypeError):
                self.error("invalid_month", str(month), "试算月份无效", incomplete=True)
        orders = {}
        for item in self.facts["orders"]:
            try:
                month = _month(item.get("month"))
                unknown = item.get("receipt_amount_unknown") is True and item.get("gross_cents") is None
                amount = None if unknown else integer(item.get("gross_cents"), minimum=0)
                orders[item["id"]] = {"id": item["id"], "month": month, "gross_cents": amount,
                                      "refund_cents": 0, "revenue_cents": amount,
                                      "cost_cents": 0, "profit_cents": amount}
                if unknown and not item.get("income_deferred") and not any(g.get('code') == 'missing_order_receipt' and g.get('id') == f"missing_order_receipt:{item['id']}"
                                       for g in self.facts['gaps']):
                    self.error('missing_order_receipt', item['id'], '订单实付未知，保留已有成本，不虚构收入',
                               incomplete=True, month=month)
            except (ValueError, TypeError) as exc:
                self.error("invalid_order", item["id"], str(exc), incomplete=True)
        refunds = []
        for item in self.facts["refunds"]:
            try:
                _month(item.get("month"))
                amount = integer(item.get("amount_cents"), minimum=0)
                order = orders.get(item.get("order_id"))
                if order is None:
                    raise ValueError("退款关联订单不存在")
                order["refund_cents"] = integer(order["refund_cents"] + amount)
                refunds.append(copy.deepcopy(item))
            except (ValueError, TypeError) as exc:
                self.error("invalid_refund", item["id"], str(exc), incomplete=True)
        for order in orders.values():
            if order["gross_cents"] is None:
                order["revenue_cents"] = None
            elif order["refund_cents"] > order["gross_cents"]:
                excess = order["refund_cents"] - order["gross_cents"]
                order["refund_excess_cents"] = excess
                self.error("refund_exceeds_revenue", order["id"],
                           f"退款比实付多 {excess/100:.2f} 元，月度试算已含此差额，订单净额待核",
                           month=order["month"], incomplete=True)
                order["revenue_cents"] = None
            else:
                order["revenue_cents"] -= order["refund_cents"]
        receivables = self.receivables(orders)
        # Only the operating view defers a channel. Receivables above keep the
        # original gross/refund, including unknown amounts, for cash matching.
        deferred = set()
        for fact in self.facts["orders"]:
            if fact.get("income_deferred") is not True:
                continue
            from app.services.unified_finance_income_policy import deferred as applies
            if not applies(fact, self.normalized["order_rule_parameters"]):
                raise ValueError("订单与渠道收入参数冲突")
            order = orders.get(fact["id"])
            if order:
                deferred.add(order["id"])
                order.update(income_deferred=True, receipt_gross_cents=order["gross_cents"],
                             receipt_refund_cents=order["refund_cents"],
                             gross_cents=0, refund_cents=0, revenue_cents=0)
        for row in refunds:
            if row["order_id"] in deferred:
                row.update(receipt_amount_cents=row["amount_cents"], amount_cents=0, income_deferred=True)
        accounts, cash_events = self.cash()
        claimed: dict[str, str] = {}
        budgets, budget_components = self.budgets(cash_events, claimed, set(orders))
        component_facts = self.unique(self.facts["components"] + self.fixed_components() + budget_components, "all_components")
        components = {}
        for item in component_facts:
            component = self.component(item, set(orders))
            if item.get("prepaid_budget"):
                component["prepaid_budget"] = True
            components[item["id"]] = component
        for identity in self.invalid_components:
            components[identity].update(actual_cents=None, reserve_cents=None, cost_cents=None, outstanding_cents=None)
        payments = self.settle(components, cash_events, claimed, receivables)
        for gap in self.facts["gaps"]:
            if gap.get("code") == "settlement_order_allocation_pending":
                # Cash was already paid but the exact liability/credit split
                # is open. Do not present an unpaid total that deducts it again.
                self.settlement_incomplete = True
            component_id = gap.get("component_id")
            reserve = gap.get("reserve_cents")
            try:
                if reserve is not None:
                    integer(reserve, minimum=0)
                    if component_id not in components or components[component_id]["cost_cents"] is None:
                        raise ValueError("异常保守金额必须由已计入的具体费用组件承担")
                    if reserve > components[component_id]["cost_cents"]:
                        raise ValueError("异常保守金额超过对应组件已计入金额")
                if type(gap.get("blocking", True)) is not bool:
                    raise ValueError("异常阻挡状态必须明确")
                self.error(gap.get("code", "source_gap"), gap["id"], gap.get("message", "来源资料未核实"),
                           action=gap.get("action") or "核对该笔真实凭证后补齐归属",
                           blocking=gap.get("blocking", True), component_id=component_id, reserve_cents=reserve,
                           month=gap.get("month"))
            except (ValueError, TypeError) as exc:
                self.error("invalid_gap_reserve", gap["id"], str(exc), incomplete=True)
        for order in orders.values():
            own_components = [row for row in components.values() if row["order_id"] == order["id"]]
            costs = [row["cost_cents"] for row in own_components]
            order["cost_cents"] = self.total(costs)
            order["confirmed_cents"] = self.total(row["actual_cents"] for row in own_components)
            order["estimated_cents"] = self.total(row["reserve_cents"] for row in own_components)
            order["rent_cents"] = self.total(row["cost_cents"] for row in own_components
                                             if row["category"] == "rent" or
                                             (row.get("fixed_source_id") and "房租" in str(row["category"])))
            # Management-only. Receivables above retain the actual gross and refunds.
            if (order["id"] in deferred and
                    self.normalized["order_rule_parameters"].get("小红书暂停实收时按成本暂计") == 1):
                amount = order["cost_cents"] if costs else None
                order.update(cost_parity=True, gross_cents=amount, revenue_cents=amount,
                             provisional_income_cents=amount)
                if amount is None:
                    self.error("parity_cost_unknown", order["id"], "成本不全，暂计收入待核",
                               month=order["month"], incomplete=True)
            order["profit_cents"] = (None if order["cost_cents"] is None or order["revenue_cents"] is None
                                      else self.total((order["revenue_cents"], -order["cost_cents"])))
        # The report period never defines the age of unsettled cash balances.
        # In particular, an explicitly empty report period must not fall back
        # to all old orders and silently report their sales as current profit.
        # A dropped/ambiguous row cannot turn into a zero-filled monthly total.
        # Cash/settlement evidence is independent from booked operating profit.
        structural_codes = {"invalid_dataset", "invalid_fact", "conflicting_identity"}
        def affected_months(error):
            candidates = []
            if error.get("month"):
                candidates.append(error["month"])
            identity = error["source_id"]
            prefix, _, suffix = identity.partition(":")
            for name in ("orders", "refunds", "components", "fixed_expenses", "budgets", "gaps"):
                raw_rows = self.normalized.get(name, [])
                if not isinstance(raw_rows, list):
                    continue
                for index, raw in enumerate(raw_rows):
                    if not isinstance(raw, dict):
                        continue
                    matches = (raw.get("id") == identity or
                               (prefix in {name, "all_components"} and raw.get("id") == suffix) or
                               (error["code"] == "invalid_fact" and prefix == name and suffix == str(index)) or
                               (error["code"] == "refund_exceeds_revenue" and name == "refunds" and raw.get("order_id") == identity))
                    if not matches:
                        continue
                    if raw.get("month"):
                        candidates.append(raw["month"])
                    elif name == "fixed_expenses":
                        try:
                            candidates.extend(_months(raw.get("start_month"), raw.get("end_month")))
                        except (ValueError, TypeError):
                            pass
                    if raw.get("component_id") in components:
                        candidates.append(components[raw["component_id"]]["month"])
            valid = set()
            for candidate in candidates:
                try:
                    valid.add(_month(candidate))
                except (ValueError, TypeError):
                    pass
            return valid or {None}

        revenue_unknown_months, cost_unknown_months = set(), set()
        for error in self.errors:
            prefix = error["source_id"].split(":", 1)[0]
            if (error["code"] in {"parity_cost_unknown", "invalid_order", "invalid_refund", "refund_exceeds_revenue", "missing_order_receipt", "unmatched_cash_order", "invalid_normalized"}
                    or (error["code"] in structural_codes and prefix in {"orders", "refunds"})):
                revenue_unknown_months.update(affected_months(error))
            if (error["code"] in {"invalid_fixed_expense", "invalid_budget", "invalid_gap_reserve", "invalid_normalized"}
                    or (error["code"] in structural_codes and prefix in {"components", "all_components", "fixed_expenses", "budgets", "gaps"})):
                cost_unknown_months.update(affected_months(error))
        for component in components.values():
            try:
                _month(component["month"])
            except (ValueError, TypeError):
                cost_unknown_months.add(None)
        historical_months = set(selected_months)
        for rows in (orders.values(), refunds, components.values()):
            for row in rows:
                try:
                    month = _month(row.get('month'))
                    if month <= self.snapshot['as_of'][:7]:
                        historical_months.add(month)
                except (ValueError, TypeError):
                    pass
        historical_months.update(month for month in revenue_unknown_months | cost_unknown_months
                                 if month is not None and month <= self.snapshot['as_of'][:7])
        all_month_rows = []
        for month in sorted(historical_months):
            unknown_revenue = None in revenue_unknown_months or month in revenue_unknown_months
            unknown_cost = None in cost_unknown_months or month in cost_unknown_months
            gross = self.total(row["gross_cents"] for row in orders.values() if row["month"] == month)
            refund = self.total(row["amount_cents"] for row in refunds if row["month"] == month)
            revenue = None if gross is None or refund is None else self.total((gross, -refund))
            order_cost = self.total(row["cost_cents"] for row in components.values() if row["month"] == month and row["order_id"] is not None)
            period_cost = self.total(row["cost_cents"] for row in components.values() if row["month"] == month and row["order_id"] is None)
            cost = self.total((order_cost, period_cost))
            profit = None if cost is None or revenue is None else self.total((revenue, -cost))
            month_components = [row for row in components.values() if row["month"] == month]
            # confirmed + estimated = total cost; neither is an extra deduction.
            confirmed = self.total(row["actual_cents"] for row in month_components)
            estimated = self.total(row["reserve_cents"] for row in month_components)
            rent = self.total(row["cost_cents"] for row in month_components
                              if row["category"] == "rent" or
                              (row.get("fixed_source_id") and "房租" in str(row["category"])))
            fixed = self.total(row["cost_cents"] for row in month_components
                               if row.get("fixed_source_id") or row["category"]=="rent")
            known_gross = self.total(row["gross_cents"] or 0 for row in orders.values() if row["month"] == month)
            known_net = None if known_gross is None or refund is None else self.total((known_gross, -refund))
            cost_ready = not unknown_cost and cost is not None
            unremarked_reserve = (self.total(
                row["cost_cents"] for row in month_components
                if row["order_id"] is None and row["category"] == "待核杂费"))
            conservative_profit = (self.total((known_net, -cost))
                                   if cost_ready and known_net is not None else None)
            aligned_profit = (self.total((conservative_profit, unremarked_reserve))
                              if conservative_profit is not None and unremarked_reserve is not None else None)
            issue_ids = {row["id"] for row in orders.values() if row["month"] == month
                         and (row["revenue_cents"] is None or row["cost_cents"] is None)}
            for err in self.errors:
                identity = str(err.get("source_id", ""))
                if err.get("month") != month:
                    continue
                key = identity.split(":")[-1]
                issue_ids.add(key if key in orders else identity.partition(":alipay:")[-1])
            anomaly_count = len(issue_ids)
            month_row = {"id": month, "month": month, "gross_cents": gross, "refund_cents": refund,
                               "revenue_cents": revenue, "order_cost_cents": order_cost,
                               "period_cost_cents": period_cost, "cost_cents": cost, "profit_cents": profit,
                               "fixed_cost_cents": fixed, "rent_cents": rent, "fixed_scope": "all_fixed_v1",
                               "estimated_cents": estimated, "confirmed_cents": confirmed,
                               "unremarked_reserve_cents": unremarked_reserve,
                               "conservative_profit_cents": conservative_profit,
                               "aligned_profit_cents": aligned_profit,
                               "anomaly_count": anomaly_count}
            if unknown_revenue or unknown_cost:
                month_row["known_subtotals"] = {key: value for key, value in month_row.items() if key.endswith("_cents")}
                if unknown_revenue:
                    month_row["revenue_cents"] = None
                    month_row["aligned_profit_cents"] = month_row["conservative_profit_cents"] = None
                if unknown_cost:
                    month_row["order_cost_cents"] = month_row["period_cost_cents"] = month_row["cost_cents"] = None
                    month_row["conservative_profit_cents"] = month_row["aligned_profit_cents"] = None
                month_row["profit_cents"] = None
            all_month_rows.append(month_row)
        month_rows = [row for row in all_month_rows if row['month'] in selected_months]
        totals = {field: self.total(row[field] for row in month_rows)
                  for field in ("gross_cents", "refund_cents", "revenue_cents", "order_cost_cents", "period_cost_cents", "cost_cents", "profit_cents",
                                "fixed_cost_cents", "rent_cents", "estimated_cents", "confirmed_cents",
                                "unremarked_reserve_cents", "conservative_profit_cents", "aligned_profit_cents", "anomaly_count")}
        cash_accounts = [row for row in accounts if row["kind"] in ("cash", "unknown")]
        current_cash_known = bool(cash_accounts) and all(not row.get("stale", True) for row in cash_accounts)
        available = self.total(row["available_cents"] for row in cash_accounts) if current_cash_known else None
        outstanding = self.total(row["outstanding_cents"] for row in components.values())
        receivable = self.total(row["receivable_cents"] for row in receivables)
        # A missing order or dropped cost row also makes the future cash total
        # incomplete, even if every surviving row has a numerical balance.
        if revenue_unknown_months:
            receivable = None
        pending_settlement = any(not c.get('deduplication_confirmed') or c.get('order_allocation_confirmed') is False
            for c in self.normalized.get('period_expense_candidates', []))
        if cost_unknown_months or self.settlement_incomplete or pending_settlement:
            outstanding = None
        refund_due = self.total(row["refund_due_cents"] for row in receivables)
        # Undated cash cannot be assigned to a profit year or silently omitted
        # from an exact cash forecast. Preserve dated profit and known balances.
        undated_cash = any(error['code'] == 'undated_cash_events' for error in self.errors)
        net_future = None if undated_cash or None in (receivable, outstanding, refund_due) else self.total((receivable, -outstanding, -refund_due))
        forecast = None if None in (available, net_future) else self.total((available, net_future))
        source_scope = self.snapshot.get('scope')
        scope = {**(copy.deepcopy(source_scope) if isinstance(source_scope, dict) else {}),
                 'profit_months': sorted(selected_months), 'cash_as_of': self.snapshot['as_of'],
                 'cash_scope': 'all_supplied_facts_through_as_of',
                 'historical_profit_months': sorted(historical_months)}
        cashflow = [{"id": "forecast-total", "as_of": self.snapshot["as_of"],
                     'cash_scope': scope['cash_scope'],
                     "available_cents": available, "receivable_cents": receivable,
                     "outstanding_cents": outstanding, "refund_due_cents": refund_due,
                     "net_future_cents": net_future, "forecast_cents": forecast,
                     "remaining_cash_cents": forecast,
                     "formula": "available_cents+receivable_cents-outstanding_cents-refund_due_cents",
                     "status": "known" if forecast is not None else "incomplete"}]
        totals.update(balance_cents=self.total(row["balance_cents"] for row in accounts) if accounts else None,
                      available_cents=available,
                      outstanding_cents=outstanding,
                      receivable_cents=receivable, refund_due_cents=refund_due,
                      net_future_cents=net_future, forecast_cents=forecast, remaining_cash_cents=forecast,
                      unallocated_payment_cents=self.total(row["unallocated_cents"] for row in payments),
                      budget_asset_cents=self.total(row["asset_cents"] for row in budgets),
                      future_cash_reserve_cents=outstanding)
        if any("known_subtotals" in row for row in month_rows):
            totals["known_subtotals"] = {
                field: self.total(row.get("known_subtotals", row).get(field) for row in month_rows)
                for field in ("gross_cents", "refund_cents", "revenue_cents", "order_cost_cents", "period_cost_cents", "cost_cents", "profit_cents")}
        datasets = {"months": month_rows, "historical_months": all_month_rows,
                    "orders": list(orders.values()), "components": list(components.values()),
                    "obligations": [{"id": row["id"], "component_id": row["id"], "month": row["month"],
                                     "cost_cents": row["cost_cents"], "paid_cents": row["paid_cents"],
                                     "outstanding_cents": row["outstanding_cents"]} for row in components.values()],
                    "accounts": accounts, "cash_events": list(cash_events.values()), "budgets": budgets,
                    "payments": payments, "refunds": refunds, "receivables": receivables,
                    "cashflow": cashflow}
        clearing = []
        for item in self.facts["receivables"]:
            oid = item.get("order_id")
            if not isinstance(oid, str) or oid not in orders:
                continue  # receivables() has already flagged the invalid order reference.
            lines = item.get("coupon_lines", [])
            sources = item.get("coupon_sources", [])
            if not isinstance(lines, list) or not isinstance(sources, list):
                self.error("invalid_coupon_detail", oid, "消费券凭据格式错误")
                continue
            for line in lines:
                if (not isinstance(line, dict) or not isinstance(line.get("source_id"), str)
                        or not line["source_id"].strip() or type(line.get("merchant")) is not bool
                        or any(type(line.get(k)) is not int or line[k] < 0 for k in ("debit", "credit"))
                        or "day" not in line):
                    self.error("invalid_coupon_detail", oid, "消费券明细缺失或无效")
                    continue
                merchant = line["merchant"]
                active = not merchant and line["source_id"] in sources
                clearing.append(dict(id=line["source_id"], order_id=oid,
                    month=str(line["day"])[:7], date=line["day"], category="商家实扣" if merchant else
                    "订单代垫" if active else "结算待核", debit_cents=line["debit"], credit_cents=line["credit"],
                    coupon_clearing_cents=line["debit"]-line["credit"] if active else 0,
                    merchant_cents=line["debit"]-line["credit"] if merchant else 0,
                    platform_credit_cents=0, **({"history":line["history"],
                        "business_date":line["history"]["payment_day"]} if line.get("history") else {})))
        datasets["coupon_clearing"] = clearing
        if "price_formula_rows" in self.normalized:
            datasets["price_calculations"] = copy.deepcopy(self.normalized["price_formula_rows"])
        return self.finish(datasets, totals, scope=scope)

    def finish(self, datasets: dict, totals: dict, *, scope=None) -> dict:
        if 'classification_rules' in self.normalized:
            from app.services.unified_finance_classification import outflow_audit, settlement_cash_links
            audit_result = {'datasets': datasets}
            audit, checks = outflow_audit(self.normalized, audit_result,
                unposted=getattr(self, "unposted", ()),
                settlement_links=settlement_cash_links(self.snapshot, audit_result))
            datasets['cash_treatment'] = audit
            import re
            from datetime import datetime
            for cash in audit:
                if cash["category"] != "平台消费券返款":
                    continue
                found = re.search(r"(?<![0-9])([0-9]{8})(?![0-9])", cash["name"])
                try:
                    day = datetime.strptime(found[1], "%Y%m%d").date().isoformat() if found else None
                except ValueError:
                    day = None
                datasets.setdefault("coupon_clearing", []).append(dict(id=cash['id'], order_id="",
                    date=cash['date'], month=day[:7] if day else "", business_date=day,
                    category="平台返款待归单", debit_cents=0, credit_cents=cash['amount_cents'],
                    coupon_clearing_cents=0, merchant_cents=0, platform_credit_cents=cash['amount_cents']))
            datasets['classification_rules'] = copy.deepcopy(self.normalized['classification_rules'])
            self.checks.extend(checks)
            for row in audit:
                if row.get('issues'):
                    # The exception must retain the real source identity so a
                    # later exact match can close it through the existing case
                    # lifecycle. A synthetic month-total ID cannot do that.
                    self.error('cash_outflow_coverage_unresolved', row['id'], '；'.join(row['issues']),
                        month=row['date'][:7], pending_cents=row['pending_cents'],
                        excess_cents=row['excess_cents'],
                        action='打开分类与支出核对，按同一流水补齐原订单、费用或资金往来依据；不能再新增一笔相同费用')
        result = {key: copy.deepcopy(self.snapshot.get(key))
                  for key in ("batch_id", "as_of", "source_version", "formula_version")}
        result["input_hash"] = digest(self.snapshot)
        result["engine_formula_version"] = FORMULA_VERSION
        result["can_publish"] = not any(row["blocking"] for row in self.errors)
        result["totals"] = totals
        result['scope'] = copy.deepcopy(scope or {})
        datasets.update(exceptions=self.errors, checks=self.checks)
        result["datasets"] = {key: sorted(rows, key=lambda row: str(row.get("id", ""))) for key, rows in datasets.items()}
        result["formula_rows"] = sorted(self.formula_rows, key=lambda row: row["id"])
        result["formula_inputs"] = copy.deepcopy(self.facts)
        from app.services.unified_finance_calculation_center import attach
        attach(result, self.snapshot)
        result["result_hash"] = digest(result)
        return result


def calculate(snapshot: dict) -> dict:
    """Return a new preview; bad rows block publication, never silently zero them."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a mapping")
    # Raw tables/source_datasets are read-only input-hash evidence, not mutable
    # calculation facts. Copying their whole history can exhaust the worker.
    # Keep normalized facts isolated because nested proof can enter the result.
    calculation_snapshot = dict(snapshot)
    if "normalized" in snapshot:
        calculation_snapshot["normalized"] = copy.deepcopy(snapshot["normalized"])
    inventory = coverage = None
    if "inventory_policy" in snapshot or "inventory_evidence" in snapshot:
        from app.services.unified_finance_inventory import (
            normalize_inventory, calculate_inventory, apply_inventory_coverage)
        inventory = calculate_inventory(normalize_inventory(snapshot), previous=snapshot.get("inventory_previous"))
        coverage = apply_inventory_coverage(calculation_snapshot.get("normalized", {}), inventory,
            snapshot.get("inventory_evidence"))
        calculation_snapshot["normalized"] = coverage["normalized"]
    from app.services.unified_finance_purchase_evidence import apply_purchase_evidence
    from app.services.unified_finance_monthly_bills import apply_monthly_supplier_bills
    purchase_rows = apply_purchase_evidence(calculation_snapshot)
    monthly_bill_rows = apply_monthly_supplier_bills(calculation_snapshot)
    if monthly_bill_rows:
        purchase_rows = list(purchase_rows) + monthly_bill_rows
    from app.services.unified_finance_cost_policy import apply as apply_cost_controls
    reviewed = apply_cost_controls(calculation_snapshot)
    from app.services.unified_finance_bridge import match_unposted
    unposted = match_unposted(calculation_snapshot)
    from app.services.unified_finance_bridge import link_statement_refunds
    link_statement_refunds(calculation_snapshot)
    calculation = _Calculation(calculation_snapshot)
    calculation.unposted = unposted
    result = calculation.run()
    if reviewed:
        by_pair = defaultdict(list)
        for span in result["formula_rows"]:
            by_pair[span["order_id"], span["category"]].append(span["cost_cents"])
        from app.services.unified_finance_cost_policy import CATEGORIES
        for row in reviewed:
            costs = by_pair[row["order_id"], CATEGORIES[row["category"]]]
            if row.get("component_id"):
                costs = [span["cost_cents"] for span in result["formula_rows"]
                         if span["component_id"] == row["component_id"]]
            row["effective_cents"] = sum(costs) if costs and None not in costs else None
        result["datasets"]["cost_resolutions"] = reviewed
    # A captured, empty source is different from an older snapshot without
    # the purchase integration. Keep the empty dataset in the batch manifest.
    purchase_source_connected = all(name in snapshot.get('tables', {}) for name in (
        'purchase_cost_links', 'purchase_cost_sources', 'purchase_cost_events', 'purchased_products'))
    if purchase_rows or purchase_source_connected:
        result['datasets']['purchase_cost_allocations'] = purchase_rows
    if inventory is not None:
        result["inventory"] = inventory
        result["inventory_coverage"] = coverage["coverage"]
        result["datasets"].update({
            "inventory_events": inventory["events"], "inventory_lots": inventory["lots"],
            "inventory_positions": inventory["positions"], "inventory_order_costs": inventory["order_costs"],
            "inventory_adjustments": inventory["cost_adjustments"],
            "inventory_purchase_allocations": inventory["purchase_allocations"],
            "inventory_assignment_adjustments": inventory["purchase_assignment_adjustments"],
            "inventory_supplier_dispositions": inventory["supplier_dispositions"],
            "inventory_coverage": coverage["coverage"],
            "inventory_state": [{"id": "inventory-state", "value": copy.deepcopy(inventory)}]})
        for failure in inventory["exceptions"] + coverage["exceptions"]:
            result["datasets"]["exceptions"].append({
                "message": "库存凭据或同范围成本联动尚未核实", "action": "核对对应库存原件与成本覆盖范围",
                **copy.deepcopy(failure)})
        for disposition in inventory["supplier_dispositions"]:
            result["datasets"]["exceptions"].append({"id": "inventory-disposition-link:" + disposition["id"],
                "code": "inventory_disposition_component_unlinked", "source_id": disposition["source_id"],
                "message": "坏件费用或供应商退款须与同一原件成本和资金记录核对，不能重复加总",
                "action": "补齐原件成本项与退款应收的唯一对应", "blocking": True})
        result["datasets"]["checks"].append({"id": "inventory-cost-and-scope", "passed":
            inventory["can_confirm"] and not coverage["exceptions"] and not inventory["supplier_dispositions"],
            "inventory_confirmed": inventory["can_confirm"], "coverage_count": len(coverage["coverage"]),
            "legacy_writes": False})
    if "account_control_evidence" in snapshot:
        _attach_account_controls(result, snapshot)
    if isinstance(snapshot.get("normalized"),dict) and "master_controls" in snapshot["normalized"]:
        from app.services.unified_finance_bridge import reconcile, compare_balances, statement_ledger
        result['datasets']['cash_ledger'] = statement_ledger(snapshot,result['datasets'])
        result['datasets']['balance_checks'] = compare_balances(snapshot,result['datasets'])
        result["datasets"]["cash_bridge"] = reconcile(result["datasets"])
    if reviewed or inventory is not None or "account_control_evidence" in snapshot or purchase_rows or purchase_source_connected or "cash_bridge" in result["datasets"]:
        # Bind original facts, not the derived procurement/inventory coverage.
        result["input_hash"] = digest(snapshot)
        result["can_publish"] = not any(row.get("blocking", True) for row in result["datasets"]["exceptions"])
        result["datasets"] = {key: sorted(rows, key=lambda row: str(row.get("id", "")))
            for key, rows in result["datasets"].items()}
        result.pop("result_hash", None)
        result["result_hash"] = digest(result)
    return result


def _attach_account_controls(result, snapshot):
    """Display captured original-file controls; never alter cash or profit values."""
    from app.services.unified_finance_period_control import digest as control_digest, cash_digest
    evidence = snapshot["account_control_evidence"]
    controls, failures, seen = [], [], set()
    if not isinstance(evidence, dict) or not isinstance(evidence.get("controls"), list):
        evidence = {"controls": [], "archive_issues": [{"code": "account_controls_contract_invalid"}]}
    pending_codes = {"full_month_original_statement_missing", "erp_rows_absent_from_original",
        "erp_control_mismatch:row_count", "erp_control_mismatch:income_cents", "erp_control_mismatch:expense_cents"}
    for captured in evidence["controls"]:
        row = copy.deepcopy(captured)
        account, month = row.get("account"), row.get("month")
        identity = "account-control:" + str(account) + ":" + str(month)
        issues = list(row.get("issues", []))
        if (account, month) in seen:
            issues.append("duplicate_account_control")
        seen.add((account, month))
        if row.get("control_hash") != control_digest({k: v for k, v in captured.items() if k != "control_hash"}):
            issues.append("account_control_evidence_changed")
        try:
            _month(month)
            if month > snapshot["as_of"][:7]:
                raise ValueError("future_account_control")
            projected = [r for r in snapshot.get("normalized", {}).get("cash_events", [])
                if r.get("account_id") == "account:" + str(account) and str(r.get("date", ""))[:7] == month
                and str(r.get("date")) <= snapshot["as_of"]]
            if row.get("cash_digest") != cash_digest(projected):
                issues.append("account_control_cash_scope_changed")
        except (ValueError, TypeError, KeyError):
            issues.append("account_control_scope_invalid")
        pending = (month == snapshot["as_of"][:7] and row.get("full_month") is False
            and not row.get("documents") and set(issues).issubset(pending_codes))
        row.update(id=identity, verification_issues=sorted(set(issues)),
            verification_status="in_progress" if pending else "verified" if not issues and row.get("ok") is True else "needs_review")
        controls.append(row)
        for issue in sorted(set(issues)):
            failures.append({"id": identity + ":" + issue, "code": "account_control_" + issue,
                "source_id": identity, "month": month, "account": account,
                "message": "本月原件核查进行中" if pending else "账户月度原件与入账流水未核平",
                "action": "等待本月原件齐备后核对" if pending else "核对原账单覆盖、笔数、收支与余额",
                "blocking": not pending})
        if not issues and row.get("ok") is not True:
            failures.append({"id": identity + ":unverified", "code": "account_control_not_verified",
                "source_id": identity, "message": "原件控制未确认", "action": "核对原件控制结果", "blocking": True})
    expected_accounts = set(evidence.get("expected_accounts", [])) | {
        str(row["id"]).removeprefix("account:") for row in snapshot.get("normalized", {}).get("accounts", [])
        if row.get("id")}
    expected_months = {row.get("month") for row in controls} | set(snapshot.get("months", []))
    for account in sorted(expected_accounts):
        for month in sorted(m for m in expected_months if isinstance(m, str) and m <= snapshot["as_of"][:7]):
            if (account, month) not in seen:
                failures.append({"id": "account-control-missing:" + account + ":" + month,
                    "code": "account_control_missing", "source_id": account, "month": month,
                    "message": "缺少该账户该月原件控制", "action": "获取对应原件并核对", "blocking": True})
    for index, issue in enumerate(evidence.get("archive_issues", [])):
        failures.append({"id": "account-archive:" + str(index), "code": "account_archive_" + str(issue.get("code")),
            "source_id": str(issue.get("file_id", "archive")), "message": "已归档原件尚未通过解析核查",
            "action": "核对原文件身份和格式", "blocking": True, "details": copy.deepcopy(issue)})
    result["datasets"]["account_controls"] = controls
    from app.services.unified_finance_directory import transaction_statistics_results
    result["datasets"]["transaction_statistics"] = transaction_statistics_results(snapshot)
    result["datasets"]["exceptions"].extend(failures)
    result["datasets"]["checks"].append({"id": "account-original-control", "passed": not any(r["blocking"] for r in failures),
        "verified_months": sum(r["verification_status"] == "verified" for r in controls),
        "in_progress_months": sum(r["verification_status"] == "in_progress" for r in controls),
        "amounts_changed": False})


def build_formula_plan(snapshot: dict) -> dict:
    """Original operands plus executable expression specifications, not copied profit."""
    result = calculate(snapshot)
    return {"input_hash": result["input_hash"], "formula_version": result["formula_version"],
            "rows": result["formula_rows"], "inputs": result["formula_inputs"],
            "can_publish": result["can_publish"], "exceptions": result["datasets"]["exceptions"]}


def verify_result_values(result: dict, observed: dict) -> dict:
    """Compare complete row sets and every expected field; offsetting errors fail."""
    differences = []
    expected_sets = result.get("datasets", {})
    observed_sets = observed.get("datasets", observed)
    for dataset in sorted(set(expected_sets) | set(observed_sets)):
        if dataset not in expected_sets or dataset not in observed_sets:
            differences.append({"dataset": dataset,
                                "code": "extra_dataset" if dataset not in expected_sets else "missing_dataset"})
        expected = expected_sets.get(dataset, [])
        actual = observed_sets.get(dataset, [])
        if not isinstance(actual, list):
            differences.append({"dataset": dataset, "code": "invalid_dataset"})
            continue
        mapping = {}
        for row in actual:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                differences.append({"dataset": dataset, "code": "invalid_row"})
            elif row["id"] in mapping:
                differences.append({"dataset": dataset, "id": row["id"], "code": "duplicate_row"})
            else:
                mapping[row["id"]] = row
        expected_map = {row["id"]: row for row in expected}
        for identity in sorted(set(expected_map) | set(mapping)):
            if identity not in expected_map or identity not in mapping:
                differences.append({"dataset": dataset, "id": identity,
                                    "code": "extra_row" if identity not in expected_map else "missing_row"})
                continue
            for field, value in expected_map[identity].items():
                candidate = mapping[identity].get(field)
                try:
                    same = type(candidate) is type(value) and digest(candidate) == digest(value)
                except (TypeError, ValueError):
                    same = False
                if field not in mapping[identity] or not same:
                    differences.append({"dataset": dataset, "id": identity, "field": field,
                                        "expected": value, "observed": candidate, "code": "value_difference"})
    return {"passed": not differences, "difference_count": len(differences), "differences": differences}


def validate_publication(result: dict, current_snapshot: dict) -> dict:
    """Reject edited output, stale source/notes/formulas, and unresolved blockers."""
    reasons = []
    original = {key: value for key, value in result.items() if key != "result_hash"}
    if result.get("result_hash") != digest(original):
        reasons.append("result_tampered")
    if result.get("input_hash") != digest(current_snapshot):
        reasons.append("source_or_notes_changed")
    fresh = calculate(current_snapshot)
    if result.get("engine_formula_version") != FORMULA_VERSION or result.get("result_hash") != fresh["result_hash"]:
        reasons.append("stale_or_different_calculation")
    if not fresh.get("can_publish") or not result.get("can_publish"):
        reasons.append("blocking_financial_exceptions")
    return {"passed": not reasons, "reasons": reasons}
