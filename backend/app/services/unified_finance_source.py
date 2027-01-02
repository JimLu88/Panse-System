"""Read-only source adapter for the new, isolated finance calculation.

Public entry point: build_snapshot(db=None, snapshot_path=..., supplements_path=...,
                                  source=None, supplements=None, as_of=None, year=2026).
Returns the ledger's integer-fen normalized contract alongside INTERNAL raw tables.
Pure health/task history is captured as full-history SQL aggregate evidence;
its original detail stays in ERP and is never represented as copied raw rows.
Only ``normalized`` is suitable for result projection; raw tables are not an API
payload. No legacy calculation, import, event, synchronization or write is called.

PostgreSQL reads require a repeatable, read-only transaction. A fresh Session is
configured before its first query; an existing transaction must already satisfy
that requirement. The caller owns rollback/close. Pending ORM changes are refused.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Mapping
from app.services.unified_finance_hash import financial_tables

from app.services.unified_finance_pricing import (
    iso_day, money_cents, normalize_parts_override, positive_quantity,
    resolve_order_pricing, prepare_price_lineage,
)

SCHEMA_VERSION = "unified-finance-source.v1"
from app.services.unified_finance_calculation_center import VERSION as FORMULA_VERSION
SOURCE_TABLES = (
    "orders", "order_details", "order_accessory_items", "order_settlements",
    "alipay_flows", "after_sales", "after_sales_payment_links", "part_purchases",
    "part_returns", "daily_operations", "outsourcing_expenses", "brand_marketing",
    "promotion_flows", "factory_orders", "factory_recon_items",
    "factory_reconciliations", "factory_settlement_payments", "packing_bills",
    "packing_payment_allocations", "supplier_bill_payments", "parts_monthly_recon", "logistics_bills",
    "wanshifu_orders", "wanshifu_bills", "staff_salaries", "samples",
    "account_balances", "shop_deposits", "accounting_periods", "pricing_sku",
    "pricing_sku_costs", "pricing_sku_version", "pricing_formula_rules",
    "materials", "material_price_history", "bom_lines", "products",
    "product_inventory", "part_inventory", "refill_records", "inventory_lock_ledger",
    "product_stock_movement", "imported_files", "temporary_campaign_versions", "temporary_campaign_executions",
    "purchase_cost_links", "purchase_cost_sources", "purchase_cost_events", "purchased_products",
)
SOURCE_COLUMN_ALLOWLIST = {
    "supplier_bill_payments": {"id", "flow_id", "bill_id", "amount"},
    "temporary_campaign_versions": {"id", "kind", "series", "revision", "payload", "created_at"},
    "temporary_campaign_executions": {"id", "version_id", "item_id", "sku_id", "status", "effective_at", "created_at"},
    "imported_files": {"id", "kind", "stored_path", "file_hash", "original_filename",
                       "row_summary", "import_job_id", "size_bytes", "created_at"},
}
from app.services import unified_finance_income_policy as income_policy
from app.services.unified_finance_custom_estimate import CUSTOM_SPECS

from app.services import unified_finance_cost_policy as cost_policy
from app.services import unified_finance_parameters as parameters

SETTING_KEYS = {
    *income_policy.KEYS, income_policy.DATE_KEY,
    "fin_fixed_cost_items", "fin_outsourcing_monthly", *cost_policy.FEE_DEFAULTS,
    "refill_freight_default", *cost_policy.PRICE_KEYS,
}
PRIVATE_FIELDS = {
    "account_no", "customer_name", "customer_phone", "customer_address",
    "buyer_nick", "recipient_name", "recipient_phone", "address", "phone",
    "counterparty_account", "value_encrypted", "password", "token",
    "extracted_customer_name", "customer_info",
}
ACCOUNT_ALIASES = {
    "支付宝-企业账号": "企业号", "支付宝-个体户私人": "个体户私账",
    "支付宝-主力号": "主力号", "支付宝-佳宝号": "佳宝号",
}
COMPONENTS = (
    ("wood", "wood_cost_est", "actual_cost"),
    ("parts", "est_parts", "actual_parts"),
    ("packing", "est_packing", "actual_packing"),
    ("logistics", "est_logistics", "actual_logistics"),
    ("install", "est_install", "actual_install"),
)


def _jsonable(value: Any) -> Any:
    from decimal import Decimal
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items() if k not in PRIVATE_FIELDS}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load(path: str | Path | None) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig")) if path else {}


def _flag_wallet_recipient_conflicts(flows, recipients):
    """Preserve conflicting payees as a veto without retaining account data."""
    groups = defaultdict(set)
    for row in flows:
        tx = str(row.get("transaction_no") or "").partition("_")[0]
        recipient = recipients.get(row.get("id"))
        if tx and row.get("account") == "主力号" and recipient:
            groups[tx].add(recipient)
    for row in flows:
        tx = str(row.get("transaction_no") or "").partition("_")[0]
        if row.get("account") == "主力号" and len(groups.get(tx, ())) > 1:
            row["wallet_recipient_conflict"] = True


def _pending_owned_transfers(rows, recipients):
    """Masked recipient similarities are review hints, never evidence of receipt."""
    by_reference, groups = defaultdict(list), defaultdict(list)
    for r in rows:
        if r.get("transaction_no"):
            by_reference[r["transaction_no"]].append(r)
        recipient = recipients.get(r["id"])
        if r.get("account") == "企业号" and re.fullmatch(r"[^\s]{2,}\([0-9]{3}\*+[0-9]{2}\)", recipient or ""):
            groups[recipient].append(r)
    result = {}
    for group in groups.values():
        witnesses, missing = [], []
        for debit in group:
            number = debit.get("transaction_no")
            if (not re.fullmatch(r"[0-9]{32}", number or "") or debit.get("transaction_type") != "其它"
                    or debit.get("remark") != "转账" or debit.get("reconciliation_type")
                    or debit.get("related_order_no") or debit.get("platform_order_no")
                    or not debit.get("transaction_time") or debit.get("balance") is None):
                break
            value = money_cents(debit.get("amount"))
            if not value or value >= 0:
                break
            peers = [r for r in by_reference[number] if r["id"] != debit["id"]]
            if not peers:
                missing.append(debit)
                continue
            peer = peers[0]
            if (len(peers) != 1 or peer.get("account") != "主力号" or peer.get("platform_order_no")
                    or peer.get("reconciliation_type") != "internal_transfer"
                    or money_cents(peer.get("amount")) != -value or not peer.get("transaction_time")):
                break
            witnesses.append((max(str(debit['transaction_time']), str(peer['transaction_time'])),
                              debit['id'], peer['id']))
        else:
            if witnesses:
                when, outgoing, incoming = min(witnesses)
                for r in missing:
                    if str(r['transaction_time']) > when:
                        result[r['id']] = {'candidate': '主力号', 'prior_debit_id': outgoing,
                                           'prior_credit_id': incoming, 'matched_references': len(witnesses)}
    return result


def snapshot_from_session(db) -> dict:
    from sqlalchemy import inspect, select, text
    from app.models import Base
    from app.services.unified_finance_source_catalog import capture_catalog_tables
    if db.new or db.dirty or db.deleted:
        raise ValueError("finance source requires a clean read-only Session")
    dialect = db.get_bind().dialect.name
    existing = db.in_transaction()
    if dialect == "postgresql":
        if not existing:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("SET TRANSACTION READ ONLY"))
        isolation = db.execute(text("SHOW transaction_isolation")).scalar_one()
        readonly = db.execute(text("SHOW transaction_read_only")).scalar_one()
        if isolation not in {"repeatable read", "serializable"} or readonly != "on":
            raise ValueError("existing finance source transaction must be repeatable-read and read-only")
    tables = {}
    status_evidence = {}
    missing = []
    with db.no_autoflush:
        available = set(inspect(db.connection()).get_table_names())
        for name in SOURCE_TABLES:
            table = Base.metadata.tables.get(name)
            if table is None or name not in available:
                missing.append(name)
                continue
            allowed=SOURCE_COLUMN_ALLOWLIST.get(name)
            columns = [c for c in table.columns if c.name not in PRIVATE_FIELDS
                       and (allowed is None or c.name in allowed)]
            query = select(*columns)
            if "id" in table.c:
                query = query.order_by(table.c.id)
            elif name in {'purchase_cost_links','purchase_cost_sources','purchased_products'}:
                query = query.order_by(*table.primary_key.columns)
            if name == "orders":
                raw_order_rows = [dict(row) for row in db.execute(select(*table.columns).order_by(table.c.id)).mappings()]
                # Pre-link same-customer bigger settled main orders for "追加" addons without exposing PII
                by_phone, by_name = defaultdict(list), defaultdict(list)
                settled_statuses = {"paid", "shipped", "signed", "completed", "success", "finished", "aftersales"}
                for r in raw_order_rows:
                    if r.get("is_refill") or r.get("status") not in settled_statuses:
                        continue
                    p_amt = money_cents(r.get("paid_amount")) or 0
                    ph = str(r.get("customer_phone") or "").strip()
                    nm = str(r.get("customer_name") or "").strip()
                    ono = str(r.get("order_no") or r.get("id"))
                    if ph:
                        by_phone[ph].append((p_amt, ono))
                    elif nm:
                        by_name[nm].append((p_amt, ono))
                sanitized_orders = []
                for r in raw_order_rows:
                    ono = str(r.get("order_no") or r.get("id"))
                    txt = " ".join(str(r.get(k) or "") for k in ("remark", "seller_memo", "buyer_message"))
                    item = _jsonable({k: v for k, v in r.items() if k not in PRIVATE_FIELDS})
                    if "追加" in txt and not r.get("is_refill"):
                        my_amt = money_cents(r.get("paid_amount")) or 0
                        ph = str(r.get("customer_phone") or "").strip()
                        nm = str(r.get("customer_name") or "").strip()
                        pool = by_phone.get(ph, []) if ph else by_name.get(nm, [])
                        bigger = [other_no for amt, other_no in pool if other_no != ono and amt > my_amt]
                        if bigger:
                            item["bigger_main_order_no"] = sorted(bigger)[0]
                    sanitized_orders.append(item)
                tables[name] = sanitized_orders
            elif name == 'alipay_flows' and 'counterparty_account' in table.c:
                flows, recipients = [], {}
                for row in db.execute(query.add_columns(table.c.counterparty_account)).mappings():
                    recipients[row['id']] = row['counterparty_account']
                    flows.append(_jsonable(dict(row)))
                _flag_wallet_recipient_conflicts(flows, recipients)
                hints = _pending_owned_transfers(flows, recipients)
                for flow in flows:
                    if flow['id'] in hints:
                        flow['possible_transfer'] = hints[flow['id']]
                tables[name] = flows
            else:
                tables[name] = [_jsonable(dict(row)) for row in db.execute(query).mappings()]
        setting = Base.metadata.tables.get("system_settings")
        settings = []
        if setting is not None and "system_settings" in available:
            rows = db.execute(select(setting.c.key, setting.c.value_plain).where(
                setting.c.key.in_(SETTING_KEYS), setting.c.is_secret.is_(False))).mappings()
            settings = [_jsonable(dict(row)) for row in rows]
        # Additional business/status pages use strict per-table column lists,
        # inside this exact same transaction. Never SELECT * from chat/users.
        for name, rows in capture_catalog_tables(db, status_evidence=status_evidence).items():
            tables.setdefault(name, rows)
        missing = [name for name in missing if name not in tables]
        purchase_evidence = []
        if tables.get('purchase_cost_links') and not set(('purchase_cost_links', 'purchase_cost_sources',
                'purchase_cost_events', 'purchased_products')).intersection(missing):
            from app.services.purchase_cost_link_service import snapshot_cost_evidence
            purchase_evidence = _jsonable(snapshot_cost_evidence(db))
        installation_evidence = {}
        if tables.get('wanshifu_orders'):
            from app.services.unified_finance_settlement_evidence import snapshot_installation_reviews
            installation_evidence = snapshot_installation_reviews(db, tables)
        split_evidence = {}
        if "data_exceptions" in available and "supplier_bill_payments" in available and tables.get("refill_records"):
            from app.services.unified_finance_historical_expenses import capture_split_reviews
            split_evidence = capture_split_reviews(db)
        freight_evidence = []
        if {"data_exceptions", "supplier_bill_payments"} <= set(available) and tables.get("logistics_bills"):
            from app.services.unified_finance_settlement_evidence import capture_freight_reviews
            freight_evidence = capture_freight_reviews(db)
        material_evidence = []
        if "data_exceptions" in available:
            from app.services.unified_finance_settlement_evidence import capture_material_reviews
            material_evidence = capture_material_reviews(db, tables)
        rent_evidence = []
        if "data_exceptions" in available and any(
                r.get("reconciliation_type") == "rent" for r in tables.get("alipay_flows", [])):
            from app.services.unified_finance_settlement_evidence import capture_rent_reviews
            rent_evidence = capture_rent_reviews(db, tables["alipay_flows"])
        tax_evidence = {}
        if "data_exceptions" in available and any(
                r.get("reconciliation_type") == "tax" for r in tables.get("alipay_flows", [])):
            from app.services.sales_tax_payment import capture as capture_sales_tax
            tax_evidence = capture_sales_tax(db)
        supplier_monthly_bills = []
        if 'supplier_bill_intakes' in available:
            from app.services.supplier_bill_intake import snapshot_completed_monthly_bills
            supplier_monthly_bills = _jsonable(snapshot_completed_monthly_bills(db))
    observed = datetime.now(timezone.utc)
    out_raw = {"observed_at": observed.isoformat(),
            "as_of": observed.astimezone(timezone(timedelta(hours=8))).date().isoformat(), "tables": tables,
            "settings": settings, "missing_tables": missing,
            "purchase_cost_evidence": purchase_evidence,
            "installation_match_evidence": installation_evidence,
            "catalog_status_aggregates": status_evidence,
            "consistency": "repeatable_read_read_only" if dialect == "postgresql" else "caller_transaction",
            "version": {"source": "sqlalchemy_read_only"}}
    from app.services.promotion_statement import capture, posted_scope
    if any(posted_scope(r) for r in tables.get("account_balances", [])):
        out_raw["promotion_statement_evidence"] = capture(
            tables.get("imported_files", []), tables.get("promotion_flows", []))
    if split_evidence:
        out_raw["verified_historical_splits"] = split_evidence
    if freight_evidence:
        out_raw["verified_freight_splits"] = freight_evidence
    if material_evidence:
        out_raw["verified_material_offsets"] = material_evidence
    if rent_evidence:
        out_raw["verified_rent_evidence"] = rent_evidence
    if tax_evidence:
        out_raw["verified_tax_evidence"] = tax_evidence
    if supplier_monthly_bills:
        out_raw["supplier_monthly_bill_evidence"] = supplier_monthly_bills
    return out_raw


def transfer_pairs(rows, as_of, timestamp, direction_overrides, date_overrides, gap):
    """One balance statement and one wallet export for the same credit.
    An extra debit is only a transfer if BOTH accounts and the timestamp agree.
    """
    groups = defaultdict(list)
    for row in rows:
        number = str(row.get("transaction_no") or "").strip()
        if number:
            groups[number].append(row)
    mirrors, paired = {}, set()
    for rows in groups.values():
        if len(rows) not in (2,3) or any(not r.get("id") or not r.get("account") for r in rows):
            continue
        a = [r for r in rows if r.get("transaction_type")=="转账" and r.get("balance") is not None]
        if len(a)!=1:
            continue
        first = a[0]
        day = iso_day(timestamp(first))
        if not day or day>as_of or str(timestamp(first))[11:19]!="08:00:00":
            continue
        try:
            amount = money_cents(first.get("amount"))
            credits = [r for r in rows if r.get("transaction_type")=="转账红包"
                       and r.get("balance") is None and r["account"]==first["account"]
                       and iso_day(timestamp(r))==day and money_cents(r.get("amount"))==amount]
            if not amount or amount<=0 or len(credits)!=1:
                continue
            second = credits[0]
            if any(r.get("reconciliation_type") or r.get("platform_order_no") or
                   str(r["id"]) in direction_overrides or r["id"] in date_overrides
                   for r in (first,second)):
                continue
            others = [r for r in rows if r not in (first,second)]
            if others:
                other = others[0]
                if (other["account"]==first["account"] or other.get("transaction_type") not in ("转账红包","手机账单支出")
                        or timestamp(other)!=timestamp(second)
                        or money_cents(other.get("amount"))!=-amount):
                    continue
                if other.get("transaction_type")=="转账红包" and not other.get("reconciliation_type") and not other.get("platform_order_no"):
                    paired.update((first["id"], other["id"]))
            mirrors[second["id"]]=first["id"]
            if not others:
                gap('transfer_credit_missing_debit','两份导出为同一入账，未找到对方扣款，保留现金不计营业收入',
                    key=f"alipay:{first['id']}", month=day[:7], blocking=True,
                    action="按交易号核对付款账户，不增记营业收入或费用")
        except (ValueError,TypeError):
            continue
    return mirrors, paired

class _Normalizer:
    def __init__(self, source: dict, as_of: str, year: int, *, fixed_cost_rules=None,
                 financial_history_start_year=None, date_evidence=None, product_lineage_evidence=None):
        self.source = source
        self.tables = source["tables"]
        self.as_of, self.year = as_of, year
        self.months = [f"{year}-{m:02d}" for m in range(1, 13) if f"{year}-{m:02d}" <= as_of[:7]]
        self.settings = {r["key"]: r.get("value_plain") for r in source.get("settings", [])}
        self.history_start_year = (financial_history_start_year if financial_history_start_year is not None else
            fixed_cost_rules.get("history_start_year", year) if isinstance(fixed_cost_rules, dict) else year)
        if type(self.history_start_year) is not int or not 2000 <= self.history_start_year <= 2100:
            raise ValueError("invalid_financial_history_start_year")
        self.supplied_fixed_rules = copy.deepcopy(fixed_cost_rules)
        self.fixed_cost_rules = None
        self.n = {k: [] for k in (
            "orders", "refunds", "components", "fixed_expenses", "accounts", "cash_events",
            "payments", "allocations", "budgets", "gaps", "price_snapshots",
            "purchase_headers", "purchase_lines", "payables", "balance_sources",
            "actual_cost_evidence", "manual_decisions", "period_expense_candidates", "receivables", "price_formula_rows", "source_coverage",
            "order_rule_rows", "return_disposals",
        )}
        from app.services.unified_finance_order_rules import load_rule_parameters
        self.master = json.loads(self.settings[parameters.KEY]) if parameters.KEY in self.settings else None
        if self.master is not None:
            required = {cost_policy.KEY, *cost_policy.PRICE_KEYS, *cost_policy.FEE_DEFAULTS, *income_policy.KEYS}
            if any(self.settings.get(k) in (None, '') for k in required):
                raise ValueError('参数总表不完整，禁止回退默认值')
            self.n['master_controls'] = {k: copy.deepcopy(v) for k, v in self.master.items() if k not in ('coupon_history', 'prior_sales', 'slab_payment_keys', 'delivery_payment_keys', 'balance_pair_keys', 'rent_receipt_keys', 'factory_groups', 'freight_split_keys', 'material_offset_keys', 'historical_split_keys')}
        self.rule_params = load_rule_parameters(self.settings)
        self.n["order_rule_parameters"] = copy.deepcopy(self.rule_params)
        self._beech_stats = {"count": 0, "total_cents": 0, "our_cents": 0, "factory_cents": 0}
        self.margin_refund_by_oid: dict[str, int] = {}
        self.margin_mirror_ids = set()
        self.split_margin_orders = set()
        self.margin_candidates = defaultdict(list)
        for flow in self.tables.get("alipay_flows", []):
            rel = str(flow.get("related_order_no") or "")
            if rel.startswith("T200P") and flow.get("transaction_type") == "其它":
                self.margin_candidates[rel[5:]].append(flow)
        self.effective_refund_by_oid: dict[str, int] = {}
        self.orders = {str(r.get("order_no")): r for r in self.tables.get("orders", [])}
        self.board_rows = defaultdict(list)
        for product in self.tables.get("pricing_sku_costs", []):
            self.board_rows[product.get("sku_code")].append(product)
        self.active_orders = {}
        self.cash_by_id = {}
        self.flows_by_no = defaultdict(list)
        self.claimed_expense_flows = set()
        self.payment_ids = set()
        self.budget_cash_ids = set()
        self.components_by_id = {}
        from app.services.unified_finance_cash_direction import repayment_corrections
        self.cash_direction_overrides, direction_gaps = repayment_corrections(
            self.tables, source.get('cash_direction_evidence'))
        for key in direction_gaps:
            self.gap('cash_direction_evidence_stale', '手机资金原件与当前流水不一致，保留原值并核对', key=key)
        from app.services.unified_finance_settlement_evidence import service_bills, installation_match_reviews
        installation_reviews = installation_match_reviews(self.tables, source.get('installation_match_evidence'))
        self.service_bill_index = service_bills(self.tables, self.as_of, installation_reviews=installation_reviews)
        self.service_holds = set()
        if self.master is not None:
            from app.services.unified_finance_settlement_evidence import service_review
            for issue in service_review(self.tables, self.as_of, self.master['guards']):
                oid, category = issue['oid'], issue['fee']
                if oid:
                    self.service_holds.add((oid, category))
                    self.service_bill_index.pop((oid, category), None)
                label = '打包' if category=='packing' else '物流'
                reason = '、'.join(issue['reasons'])
                clue = '；原单号线索 '+issue['candidate'] if issue['candidate'] else ''
                observed = '金额缺失' if issue['amount'] is None else f"{issue['amount']/100:.2f}元"
                self.gap('service_order_identity_review', f"{label} {issue['source']} {oid} {observed} {reason}{clue}",
                         key=issue['source'], month=(issue['day'] or '')[:7] or None,
                         reserve=issue['amount'], blocking=True,
                         action='核对原单、改拍或补发凭证。保留原始金额和已有预留，不另加费用。')
        self.install_review_by_order = defaultdict(list)
        for row in self.tables.get('wanshifu_orders', []):
            review = installation_reviews[str(row['id'])]
            if row.get('matched_order_no'):
                self.install_review_by_order[str(row['matched_order_no'])].append((row,review))
            if row.get('matched_order_no') and review['state'] == 'pending_review':
                self.gap('installation_order_match_review',
                    '安装费用归属待核：' + '；'.join(review['reasons']),
                    key=f'wanshifu_orders:{row["id"]}', reserve=self.amount(row, 'net_amount'),
                    action='核对原安装单与订单身份后精确确认归属；原金额和现金保留，不重复扣费')
        self.factory = defaultdict(list)
        for row in self.tables.get("factory_orders", []):
            if not row.get("voided_at") and row.get("factory_cost_type") != "same_order_topup":
                self.factory[str(row.get("platform_order_no"))].append(row)
        self.date_evidence = copy.deepcopy(date_evidence)
        self.cash_date_overrides = {}
        self._prepare_date_evidence()
        from app.services.unified_finance_cash_direction import migration_facts
        credits, self.statement_dates, self.statement_mirrors = migration_facts(
            self.tables, source.get("cash_direction_evidence"), self.date_evidence)
        from app.services.unified_finance_period_control import archive_time_facts
        _, original_dates = archive_time_facts(self.tables, source.get("cash_direction_evidence"))
        if original_dates.keys() & (self.statement_dates.keys() | self.statement_mirrors.keys() | self.cash_date_overrides.keys()):
            raise ValueError("enterprise_date_overlap")
        self.statement_dates.update(original_dates)
        self._mirror_times = self._archive_mirror_times(original_dates)
        from app.services.unified_finance_cash_direction import phone_time_facts
        phone_dates = phone_time_facts(self.tables, source.get("cash_direction_evidence"))
        if phone_dates.keys() & (self.statement_dates.keys() | self.statement_mirrors.keys() | self.cash_date_overrides.keys()):
            raise ValueError("phone_date_overlap")
        self.statement_dates.update(phone_dates)
        if any(k not in self.cash_date_overrides or str(k) in self.cash_direction_overrides for k in credits):
            raise ValueError("migration_credit_conflict")
        self.cash_direction_overrides.update({str(k):v for k,v in credits.items()})
        self.product_lineage_evidence=copy.deepcopy(product_lineage_evidence)
        self.price_lineage=prepare_price_lineage(self.source,self.product_lineage_evidence)
        self.price_lineage_gaps=set()
        policies=[r for r in self.tables.get('temporary_campaign_versions',[]) if r.get('kind')=='coupon_policy']
        self.coupon_policy=max(policies,key=lambda r:r['revision']) if policies else None
        if self.master is not None:
            windows = (self.coupon_policy or {}).get('payload',{}).get('windows',[])
            original = [{k:w[k] for k in ('start_date','end_date','estimate_rate','mode')} for w in windows]
            if len(windows) != 1 or original != self.master['source']['coupon']:
                raise ValueError('活动源版本有变，先核对总表时间与承担方式')
            self.coupon_policy = copy.deepcopy(self.coupon_policy)
            self.coupon_policy['payload']['windows'][0].update(self.master['window'])
        if self.coupon_policy:
            from app.services.dated_coupon_cost import validate_windows
            validate_windows(self.coupon_policy['payload']['windows'])

    def coupon_window(self, order):
        if not self.coupon_policy or order.get('platform','淘宝') not in ('淘宝','天猫','taobao','tmall'):
            return None
        day=iso_day(order.get('order_date'))
        return next((w for w in self.coupon_policy['payload']['windows']
                     if day and w['start_date']<=day<=w['end_date']),None)

    def _prepare_date_evidence(self):
        """Use previously verified original workbook cells, never ID/import dates."""
        if self.date_evidence is None:
            return
        evidence = self.date_evidence
        if (not isinstance(evidence, dict) or evidence.get("schema") != "alipay-transaction-date-evidence.v1"
                or evidence.get("currency") != "CNY" or not isinstance(evidence.get("rows"), list)
                or not isinstance(evidence.get("source_documents"), list)
                or evidence.get("rows_sha256") != _digest(evidence["rows"])):
            raise ValueError("invalid_cash_date_evidence_contract")
        documents = {}
        for document in evidence["source_documents"]:
            if (not isinstance(document, dict) or not document.get("document_id")
                    or document["document_id"] in documents or document.get("currency") != "CNY"
                    or document.get("provenance") != "legacy_migration_workbook"
                    or not re.fullmatch(r"[0-9a-f]{64}", str(document.get("sha256", "")))
                    or not document.get("account") or not document.get("sheet")):
                raise ValueError("invalid_cash_date_evidence_document")
            documents[document["document_id"]] = document
        flows = defaultdict(list)
        anchors = defaultdict(list)
        for flow in self.tables.get("alipay_flows", []):
            flows[flow.get("id")].append(flow)
            try:
                anchor = (flow.get("account"), flow.get("transaction_no"), flow.get("transaction_type"),
                          money_cents(flow.get("amount")), money_cents(flow.get("balance")))
            except ValueError:
                continue
            anchors[anchor].append(flow.get("id"))
        seen_flows, seen_cells = set(), set()
        for row in evidence["rows"]:
            if not isinstance(row, dict) or not isinstance(row.get("source"), dict):
                raise ValueError("invalid_cash_date_evidence_row")
            basis = row.get("source", {})
            document = documents.get(basis.get("document_id"), {})
            number = basis.get("row")
            if (type(row.get("flow_id")) is not int or row["flow_id"] in seen_flows
                    or type(number) is not int or number < 3
                    or (basis.get("document_id"), basis.get("sheet"), number) in seen_cells):
                raise ValueError("invalid_cash_date_evidence_duplicate_or_identity")
            seen_flows.add(row["flow_id"])
            seen_cells.add((basis.get("document_id"), basis.get("sheet"), number))
            try:
                china_timezone = timezone(timedelta(hours=8))
                original_time = datetime.fromisoformat(basis["original_transaction_time"])
                parsed_time = datetime.fromisoformat(row["transaction_time"])
                if original_time.tzinfo is None:
                    original_time = original_time.replace(tzinfo=china_timezone)
                original_amount = money_cents(basis["original_amount"])
                original_balance = money_cents(basis["original_balance"])
            except (ValueError, TypeError, KeyError):
                raise ValueError("invalid_cash_date_evidence_original_cells") from None
            amount, balance = row.get("expected_amount_cents"), row.get("expected_balance_cents")
            if (type(amount) is not int or not amount or type(balance) is not int
                    or original_amount is None or original_balance is None
                    or abs(original_amount) != abs(amount) or original_balance != balance
                    or parsed_time.tzinfo is None or parsed_time != original_time
                    or document.get("account") != row.get("account")
                    or document.get("sheet") != basis.get("sheet")
                    or basis.get("original_transaction_no") != row.get("transaction_no")
                    or basis.get("original_transaction_type") != row.get("transaction_type")
                    or any(basis.get(key) != f"{column}{number}" for key, column in
                           (("time_cell", "A"), ("transaction_no_cell", "B"), ("amount_cell", "F"), ("balance_cell", "H")))):
                raise ValueError("invalid_cash_date_evidence_original_identity")
            # Equivalent instants may have different calendar dates in UTC.
            # The account's month/cutoff is always the original China-local day.
            effective_time = parsed_time.astimezone(china_timezone).isoformat()
            transaction_type = row["transaction_type"]
            if ((transaction_type in {"收入", "退款（交易退款）"} and amount < 0)
                    or (transaction_type in {"支出", "在线支付", "收费"} and amount > 0)
                    or transaction_type not in {"收入", "退款（交易退款）", "支出", "在线支付", "收费", "转账"}):
                raise ValueError("invalid_cash_date_evidence_direction")
            anchor = (row["account"], row["transaction_no"], transaction_type, amount, balance)
            matched = flows.get(row["flow_id"], [])
            if len(matched) != 1 or anchors.get(anchor) != [row["flow_id"]]:
                self.gap("cash_date_evidence_stale", "原交易日期凭据与当前流水身份、金额或余额不符，未套用日期",
                         key=str(row["flow_id"]), blocking=True)
                continue
            flow = matched[0]
            if iso_day(flow.get("transaction_time")):
                if iso_day(flow["transaction_time"]) != iso_day(effective_time):
                    self.gap("cash_date_evidence_conflict", "当前流水日期与原表日期不一致，保留当前原值并待核",
                             key=str(row["flow_id"]), blocking=True)
                continue
            self.cash_date_overrides[row["flow_id"]] = {"transaction_time": effective_time,
                "document_sha256": document["sha256"], **copy.deepcopy(basis),
                "expected_amount_cents": amount, "currency": "CNY", "original_erp_transaction_time": flow.get("transaction_time"),
                "scope": "date_only_existing_signed_amount_preserved"}

    def _archive_mirror_times(self, dates):
        """Use the verified bank clock for exact, one-to-one ERP settlement copies only."""
        if not dates:
            return {}
        from app.services.unified_finance_platform_extras import statement_key
        statements = self.tables.get("order_settlements", [])
        counts = Counter(r.get("pay_no") for r in statements)
        copies = {r["pay_no"]: r for r in statements if r.get("source") == "alipay"
                  and r.get("pay_no") and counts[r["pay_no"]] == 1}
        result = {}
        for flow in self.tables.get("alipay_flows", []):
            basis = dates.get(flow.get("id"))
            if not basis:
                continue
            key = statement_key(flow)
            row = copies.get(key)
            if (not row or not row.get("order_no")
                    or flow.get("related_order_no") != "T200P" + str(row["order_no"])
                    or str(flow.get("platform_order_no") or "") != str(row["order_no"])
                    or flow.get("transaction_type") != row.get("entry_type")
                    or str(row.get("settle_time")) != str(basis["original_erp_transaction_time"])):
                continue
            try:
                value = money_cents(flow.get("amount"))
                if (value and money_cents(row.get("income")) == max(0, value)
                        and money_cents(row.get("expense")) == max(0, -value)):
                    result[key] = basis["original_timestamp"]
            except (TypeError, ValueError):
                continue
        return result

    def settlement_timestamp(self, row):
        return self._mirror_times.get(row.get("pay_no"), row.get("settle_time"))

    def cash_timestamp(self, row):
        direction = self.cash_direction_overrides.get(str(row.get("id")), {})
        if direction.get("basis") == "balance_withdrawal":
            return direction["transaction_time"]
        if row.get("id") in self.statement_dates:
            original = self.statement_dates[row["id"]]
            return original.get("original_timestamp", original["transaction_time"])
        return (row.get("transaction_time") if iso_day(row.get("transaction_time")) else
                self.cash_date_overrides.get(row.get("id"), {}).get("transaction_time"))

    def gap(self, code, message, *, key="", reserve=None, component=None, blocking=False, action=None, month=None):
        self.n["gaps"].append({"id": f"{code}:{key}", "code": code, "message": message,
            "action": action or "核对原始凭证和明确归属后以更正版本补齐；保留当前有依据预留",
            "reserve_cents": reserve if component else None,
            "observed_amount_cents": reserve, "component_id": component, "blocking": blocking,
            "month": month or self.components_by_id.get(component, {}).get("month")})

    def amount(self, row, field, key=""):
        try:
            return money_cents(row.get(field))
        except ValueError:
            self.gap("invalid_amount", f"{field}不是有效金额", key=f"{key}:{field}")
            return None

    def month(self, value):
        day = iso_day(value)
        # Report months filter profit only. Unsettled obligations and actual
        # cash from an earlier year must remain in the same as-of ledger.
        return day[:7] if day and day <= self.as_of else None

    def component(self, oid, month, category, estimate, *, reserve=None, actual=None,
                  evidence=None, source_basis=None, key=None):
        identity = key or f"order:{oid}:{category}"
        row = {"id": identity, "order_id": oid, "month": month, "category": category,
               "quantity": 1, "estimate_cents": estimate, "conservative_cents": reserve,
               "actuals": [], "source_basis": source_basis or {}}
        if actual is not None:
            row["actuals"] = [{"id": f"{identity}:actual", "start": 0, "quantity": 1,
                               "amount_cents": actual, "final": True, "evidence": evidence}]
        self.n["components"].append(row)
        self.components_by_id[identity] = row
        if estimate is None and reserve is None and actual is None:
            self.gap("missing_cost_basis", "此费用尚无金额依据，不能当作0元", key=identity,
                     component=identity, blocking=True)
        return row

    def _detect_margin_order_refund(self, oid: str, gross: int | None, stored_refund: int | None) -> tuple[int, str | None, list[str]]:
        """Identify verified enterprise Alipay guarantee-funded order refunds when stored refund_amount == 0."""
        if int(self.rule_params["保证金退款归位开关"]) != 1:
            return 0, None, []
        if gross is None or gross <= 0 or (stored_refund or 0) > 0:
            return 0, None, []
        from app.services.unified_finance_settlement_evidence import margin_order_id, margin_mirrors
        matched_flows = []
        seen_identities = set()
        for flow in self.margin_candidates.get(oid, ()):
            day = iso_day(self.cash_timestamp(flow))
            if not day or day > self.as_of:
                continue
            acc = ACCOUNT_ALIASES.get(flow.get("account"), flow.get("account"))
            if acc != "企业号" or margin_order_id(flow) != oid:
                continue
            amt = self.amount(flow, "amount", f"flow:{flow.get('id')}")
            if amt is None or amt >= 0:
                continue
            dedup_id = (acc, flow.get("transaction_no"), flow.get("transaction_type"), amt,
                        self.amount(flow, "balance", f"flow:{flow.get('id')}"),
                        self.cash_timestamp(flow) if flow.get("balance") is None else None)
            if dedup_id in seen_identities:
                continue
            seen_identities.add(dedup_id)
            matched_flows.append((flow, -amt, day))
        if not matched_flows:
            return 0, None, []
        total_margin = sum(v for _, v, _ in matched_flows)
        if total_margin <= 0 or total_margin > gross:
            return 0, None, []
        tx_nos = sorted({str(f.get("transaction_no") or "") for f, _, _ in matched_flows if f.get("transaction_no")})
        latest_day = max(d for _, _, d in matched_flows)
        self.margin_mirror_ids.update(margin_mirrors(
            [(str(f["transaction_no"]), v) for f, v, _ in matched_flows],
            [r for r in self.tables.get("after_sales", []) if r.get("platform_order_no") == oid]))
        return total_margin, latest_day, tx_nos

    def _register_return_disposal(
        self,
        o: dict[str, Any],
        oid: str,
        month: str,
        gross: int,
        eff_refund: int,
        *,
        default_status: str,
        wood_cents: int,
        parts_cents: int,
        srv_breakdown: dict[str, int],
        has_wood_bill: bool,
        source_state: str,
        treatment: str,
        default_recovery_cents: int = 0,
    ) -> tuple[int, int, int]:
        from app.services.unified_finance_return_disposal import compute_disposal_loss_cents
        pending_pct = int(self.rule_params["退货待处置计损百分数"])
        body_orig = max(0, int(wood_cents or 0)) + max(0, int(parts_cents or 0))
        srv_total = sum(max(0, int(v or 0)) for v in srv_breakdown.values())
        rec_c = max(0, int(default_recovery_cents or 0))
        net_body, total_loss, saved_c = compute_disposal_loss_cents(
            default_status, body_orig, rec_c, srv_total, pending_pct
        )
        label_parts = [str(o.get(k) or "").strip() for k in ("product_name", "sku", "sku_code") if str(o.get(k) or "").strip()]
        fo_nos = ",".join(str(r.get("factory_order_no") or "") for r in self.factory.get(oid, []) if r.get("factory_order_no"))
        self.n["return_disposals"].append({
            "id": oid,
            "order_id": oid,
            "month": month,
            "product_label": " / ".join(dict.fromkeys(label_parts))[:120],
            "factory_nos": fo_nos,
            "source_return_state": source_state,
            "default_status": default_status,
            "effective_status": default_status,
            "human_note": "",
            "target_order_id": "",
            "recovery_cents": rec_c,
            "gross_cents": int(gross or 0),
            "refund_cents": int(eff_refund or 0),
            "wood_actual_cents": max(0, int(wood_cents or 0)),
            "parts_incurred_cents": max(0, int(parts_cents or 0)),
            "service_incurred_cents": srv_total,
            "service_breakdown_cents": {k: max(0, int(srv_breakdown.get(k) or 0)) for k in ("packing", "logistics", "install")},
            "net_body_loss_cents": net_body,
            "total_loss_cents": total_loss,
            "saved_cents": saved_c,
            "has_wood_bill": bool(has_wood_bill),
            "treatment": treatment,
        })
        return net_body, total_loss, saved_c

    def normalize_orders(self):
        from app.services.unified_finance_settlement_evidence import confirmed_child_returns, split_margin_proof
        from app.services.unified_finance_settlement_evidence import aggregate_partial_refunds
        aggregate_returns = aggregate_partial_refunds(self.tables, self.as_of)
        self.child_returns = confirmed_child_returns(self.tables, self.as_of)
        returned = {str(a.get("platform_order_no")) for a in self.tables.get("after_sales", [])
                    if a.get("second_inbound_confirmed") == "已确认"}
        aftersales_by_oid = defaultdict(list)
        for a in self.tables.get("after_sales", []):
            pno = str(a.get("platform_order_no") or "")
            aftersales_by_oid[pno].append(a)
            if pno.startswith("T200P"):
                aftersales_by_oid[pno[5:]].append(a)
        receipt_net = defaultdict(int)
        for flow in self.tables.get("alipay_flows", []):
            day = iso_day(self.cash_timestamp(flow))
            if day and day <= self.as_of and flow.get("reconciliation_type") in {"customer_payment", "refund", "refund_out"}:
                value = self.amount(flow, "amount", f"flow:{flow.get('id')}")
                if value is not None:
                    pno = str(flow.get("platform_order_no") or "")
                    if not pno and str(flow.get("related_order_no") or "").startswith("T200P"):
                        pno = str(flow.get("related_order_no"))[5:]
                    receipt_net[pno] += value
        from app.services.unified_finance_monthly_bills import retained_sku
        details = defaultdict(list)
        for line in self.tables.get("order_details", []):
            details[str(line.get("order_no"))].append(line)
        for o in income_policy.dated_orders(self.tables.get("orders", []), self.settings, money_cents):
            oid = str(o.get("order_no") or o.get("id"))
            month = self.month(o.get("order_date"))
            if not iso_day(o.get("order_date")) and not o.get("is_refill") and o.get("status") not in {"pending_payment","closed","cancelled"}:
                self.gap("undated_paid_order", "订单缺下单日，保留在未分月清单", key=oid, blocking=True,
                         action="核对原始下单日，不用订单录入时间替代")
            if not month or o.get("is_refill"):
                continue
            if o.get("status") in {"pending_payment", "cancelled", "closed"}:
                # Cancellation never makes the old quoted/paid column sales.
                # Preserve recorded costs separately, without recreating the
                # whole furniture estimate or silently deleting incurred loss.
                for category, _, field in COMPONENTS:
                    value = self.amount(o, field, oid)
                    if value is not None and value > 0:
                        cid = f"inactive-cost:{oid}:{category}"
                        sources = self.install_review_by_order.get(oid, [])
                        if category=="install" and self.rule_params["错挂安装费按完工月预留"] and len(sources)==1:
                            service, review = sources[0]
                            day = iso_day(service.get("finished_time"))
                            if (review["state"]=="pending_review" and day and day<iso_day(o["order_date"])
                                    and self.amount(service,"net_amount",oid)==value and service.get("wsf_order_no")
                                    and sum(r.get("wsf_order_no")==service["wsf_order_no"] for r in self.tables["wanshifu_orders"])==1):
                                self.component(None,day[:7],"安装归属待核",value,reserve=value,key=cid,
                                    source_basis={"source_id":f"wanshifu_orders:{service['id']}",
                                        "original_order_id":oid,"original_category":category,"finished":day,
                                        "original_month":month,"attribution_pending":True})
                                self.gap("installation_attribution_pending","安装早于已取消订单，按完工月保留一次，真实订单待核",
                                         key=cid,component=cid,reserve=value,month=day[:7],blocking=True)
                                continue
                        self.component(None, month, "取消订单待核费用", value, reserve=value, key=cid,
                            source_basis={"source_id": f"orders:{o.get('id')}:{field}",
                                          "original_order_id": oid, "original_category": category})
                        self.gap("inactive_order_incurred_cost", "关闭或取消订单留存费用，保留金额核实成本去向，不计销售收入",
                                 key=cid, component=cid, reserve=value, month=month, blocking=True)
                if receipt_net[oid] > 0:
                    self.gap("inactive_order_net_receipt", "关闭或取消订单仍有净收款，保留现金并核查退款/订单状态，不作销售收入",
                             key=oid, month=month, blocking=True)
                continue
            original = o
            o = retained_sku(original, details[oid])
            if o.get("retained_suborder") or o.get("uncertain_sku"):
                self.gap("returned_material_usage", "主规格已退，按留存商品核算；退货前耗材另核" if o.get("retained_suborder")
                         else "已退主规格与留存子单无法唯一核实，停止月结分摊", key=oid, month=month, blocking=True,
                         action="核对退货前实际用料和子单，保留原票")
                self.n["manual_decisions"].append({"decision":"partial_return_sku_review","order_id":oid,
                    "original_sku":original.get("sku_code"),"retained_suborder":o.get("retained_suborder")})
            defer = income_policy.deferred(o, self.rule_params)
            gross = self.amount(o, "paid_amount", oid)
            if gross is None:
                if o.get("status") not in {"pending_payment", "cancelled", "closed"}:
                    self.gap("deferred_receipt_missing" if defer else "missing_order_receipt", "订单实付未知，未虚构收入", key=oid, blocking=True, month=month)
            if gross is not None and gross <= 0:
                continue
            stored_refund = self.amount(o, "refund_amount", oid)
            gross_evidence = None
            if gross is not None:
                gross, gross_evidence = self.verified_refunded_gross(o, gross, stored_refund)
            margin_refund, margin_day, margin_txs = self._detect_margin_order_refund(oid, gross, stored_refund)
            split_margin = None
            if (stored_refund and gross and oid not in self.child_returns
                    and int(self.rule_params["保证金退款归位开关"]) == 1
                    and len(self.margin_candidates.get(oid, ())) >= 2):
                split_margin = split_margin_proof(self.tables, o, self.margin_candidates[oid], self.as_of)
            if split_margin and gross == split_margin["amount_cents"] and stored_refund == split_margin["stored_cents"]:
                # Both debits have a T200P parent. Receivables already settle them.
                # Do not also clear them via the unassigned child-payment path.
                self.split_margin_orders.add(oid)
                margin_refund = gross - stored_refund
                margin_day, margin_txs = split_margin["date"], [split_margin["transaction_no"]]
                self.n["manual_decisions"].append({"order_id": oid, "decision": "split_margin_return",
                    "legacy_write": False, **split_margin})
                self.gap("child_return_disposition", "保证金分次退清，保留发货成本，核实退货去向",
                    key=oid, month=month, blocking=True, action="核实是否回收入库或由工厂承担")
            if margin_refund > 0:
                self.margin_refund_by_oid[oid] = margin_refund
            refund = (stored_refund or 0) + margin_refund if (stored_refund is not None or margin_refund > 0) else None
            proof = self.child_returns.get(oid)
            if proof and proof["amount_cents"] == gross and not refund:
                refund = gross
                self.n["refunds"].append({"id": f"order:{oid}:refund", "order_id": oid,
                    "month": month, "amount_cents": refund, "event_date": proof["date"],
                    "source_basis": "verified_child_debits_with_parent_payment_and_settlement"})
                self.n["manual_decisions"].append({"order_id": oid, "decision": "confirmed_child_returns",
                    "legacy_write": False, **proof})
                if o.get("ship_date"):
                    self.gap("child_return_disposition", "已全额退款，保留发货成本，核实退货去向",
                        key=oid, month=month, blocking=True, action="按退回、报废或工厂分担凭证核实成本")
            partial = aggregate_returns.get(oid)
            if partial and partial.get("already_net"):
                if gross == partial["receipt_cents"] and refund == stored_refund == partial["amount_cents"]:
                    stored_refund = refund = 0
                    self.n["manual_decisions"].append({"order_id": oid, "decision": "aggregate_refund_already_net",
                        "legacy_write": False, **partial})
            elif partial and refund == 0 and gross == self.amount(o, "paid_amount", oid):
                refund = partial["amount_cents"]
                self.n["refunds"].append({"id": f"order:{oid}:refund", "order_id": oid,
                    "month": month, "amount_cents": refund, "event_date": partial["date"],
                    "source_basis": "aggregate_settlement_partial_refund"})
                self.n["manual_decisions"].append({"order_id": oid, "decision": "aggregate_partial_refund",
                    "legacy_write": False, **partial})
            self.effective_refund_by_oid[oid] = refund or 0
            self.active_orders[oid] = o
            self.n["orders"].append({"id": oid, "month": month, "gross_cents": gross,
                **({"platform":"小红书","income_deferred":defer} if o.get("platform")=="小红书" else {}),
                **({"date_evidence":o["date_evidence"]} if o.get("date_evidence") else {}),
                **({"receipt_amount_unknown": True} if gross is None else {}),
                "status": o.get("status"), "order_date": iso_day(o.get("order_date")),
                "ship_date": iso_day(o.get("ship_date")), "sku_code": o.get("sku_code"),
                "quantity": positive_quantity(o.get("qty")), "is_custom": bool(o.get("is_custom")),
                "is_customer_delayed": bool(o.get("is_customer_delayed")), "source_id": f"orders:{o.get('id')}",
                **({"gross_evidence": gross_evidence} if gross_evidence else {})})
            if stored_refund and stored_refund > 0:
                self.n["refunds"].append({"id": f"order:{oid}:refund", "order_id": oid,
                    "month": month, "amount_cents": stored_refund,
                    "event_date": iso_day(o.get("refund_date")) or (split_margin or {}).get("date"),
                    "source_basis": "stored_order_refund; order-month operating view"})
            if margin_refund > 0:
                self.n["refunds"].append({"id": f"order:{oid}:margin_refund", "order_id": oid,
                    "month": month, "amount_cents": margin_refund, "event_date": margin_day,
                    "source_basis": "verified_alipay_guarantee_refund; parameter_switched_order_refund"})
                self.n["manual_decisions"].append({
                    "order_id": oid, "decision": "margin_refund_reclassified_to_order_refund",
                    "amount_cents": margin_refund, "transaction_nos": margin_txs, "legacy_write": False,
                })
            if gross is not None and refund is not None and refund > gross:
                self.gap("refund_exceeds_receipt", "退款超过原实付，保留原数待核", key=oid, reserve=refund, month=month)
            price = resolve_order_pricing(o, self.source, lineage_index=self.price_lineage)
            lineages=[price['source_lineage']]
            while lineages:
                lineage=lineages.pop()
                lineages.extend(lineage.get('children',[]))
                if lineage['status'] not in {'original_row_unavailable','stale_source_anchor'}:
                    continue
                ident=f"{lineage['target_table']}:{lineage['target_id']}"
                if ident not in self.price_lineage_gaps:
                    self.price_lineage_gaps.add(ident)
                    self.gap('product_original_row_unproven',
                        '产品价格保留ERP版本金额；原Excel行凭据缺失或与当前版本不符，未假称原表来源已核实',
                        key=ident,action='按精确SKU、价格版本和原文件单元格核实，不用后来价格覆盖旧订单')
            self.n["price_snapshots"].append(price)
            self.n["price_formula_rows"].extend(price["formula_rows"])
            override = normalize_parts_override(o.get("parts_override"))
            if o.get("parts_override") is not None:
                # The adapter's internal source can contain remarks. Published
                # decisions carry only named flags/amounts and source identity.
                safe_meta = {k: v for k, v in override["metadata"].items() if k in {
                    "parts_total_confirmed", "socket_addon_confirmed", "confirmed_socket_qty",
                    "socket_qty", "confirmed_socket_unit_cost", "parts_unit_cost",
                    "confirmed_socket_total", "confirmed_socket_freight", "freight_per_order", "primary_order_no",
                    "factory_aftersales_deduction_excluded", "confirmed_at", "rule_version"}
                    and not isinstance(v, (dict, list))}
                self.n["manual_decisions"].append({"order_id": oid,
                    "amounts_cents": override["amounts_cents"], "metadata": safe_meta,
                    "issues": override["issues"], "source_id": f"orders:{o.get('id')}:parts_override"})
            from app.services.unified_finance_order_rules import detect_primary_order_transfer, is_sample_order
            primary_transfer_early = detect_primary_order_transfer(o, oid, self.orders)
            if oid in returned and not primary_transfer_early and not is_sample_order(o, gross, self.rule_params) and gross is not None and refund is not None and refund >= gross:
                # Receiving a return does not establish a subsequent sale.
                sunk_operands = {
                    "原实付输入分": gross, "原退款输入分": refund, "商品规则已知": 1,
                    "实收已知": 1, "五分项预估齐全": 1,
                }
                srv_map = {}
                for category, estimate_field, actual_field in COMPONENTS[2:]:
                    actual = self.amount(o, actual_field, oid)
                    estimate = self.amount(o, estimate_field, oid)
                    settled_val = actual if actual is not None else (estimate or 0)
                    srv_map[category] = settled_val
                    self.component(
                        oid, month, category, settled_val,
                        actual=actual if actual is not None else None,
                        evidence={"source": "after_sales.second_inbound_confirmed", "field": actual_field} if actual is not None else None,
                        source_basis={"returned_goods": True, "field": actual_field},
                    )
                    cn = {"packing": "打包", "logistics": "物流", "install": "安装"}[category]
                    sunk_operands[f"实账{cn}分"] = settled_val
                    sunk_operands[f"有{cn}实账"] = 1
                self.n["manual_decisions"].append({"order_id": oid, "decision": "confirmed_return_inbound",
                                                   "source": "after_sales.second_inbound_confirmed"})
                from app.services.unified_finance_order_rules import is_sample_order
                w_act = self.amount(o, "actual_cost", oid) or 0
                fo_bills = [self.amount(r, "factory_bill_amount", f"factory:{r.get('id')}") or 0 for r in self.factory.get(oid, []) if r.get("factory_bill_amount") is not None]
                w_orig = max(w_act, sum(fo_bills))
                if not is_sample_order(o, gross, self.rule_params) and (
                    w_orig > 0
                    or gross >= self.rule_params["退货入库复核门槛分"]
                    or str(o.get("sku") or "").strip() in {"大件家具定制", "小件家具定制"}
                ):
                    loss, _, _ = self._register_return_disposal(
                        o, oid, month, gross, refund,
                        default_status="待处置压库中",
                        wood_cents=w_orig,
                        parts_cents=self.amount(o, "actual_parts", oid) or 0,
                        srv_breakdown=srv_map,
                        has_wood_bill=sum(fo_bills) > 0,
                        source_state="ERP售后已确认二次入库",
                        treatment="已入库，待核后续去向。计入本体预留及履约损失。",
                    )
                    self.gap("return_disposition_required", "退货入库待核实去向", key=oid, month=month,
                             blocking=True, action="核对退货实物、处置凭证及接收订单")
                    if loss:
                        self.component(oid, month, "unallocated_product_cost", loss,
                                       source_basis={"rule":"return_pending","estimated_not_actual":True})
                        sunk_operands.update({"五分项预估齐全":0,"原整单预估分":loss+sum(srv_map.values())})
                    self._record_order_rule(o, oid, gross, refund, "常规五分项", sunk_operands,
                                            "退货入库保留本体暂估及履约费用，待核处置")
                else:
                    self._record_order_rule(o, oid, gross, refund, "退货入库仅留实损", sunk_operands,
                                            "已知履约费用，未取得商品处置凭证")
            elif self.manual_physical(o, oid, month, override, gross=gross, refund=refund):
                pass
            else:
                self.physical(o, oid, month, price, gross=gross, refund=refund)
            if o.get("platform")=="小红书" and not defer:
                self.gap("channel_fee_review","小红书订单不套用淘宝消费券，需按原件核平台费用",key=oid,month=month,blocking=True)
            if defer:
                self.n["manual_decisions"].append({"order_id":oid,"decision":"defer_channel_income",
                    "receipt_cents":gross,"refund_cents":refund,"legacy_write":False})
                self.gap("deferred_channel_fee_review","小红书单独核对平台费和税，不套淘宝活动费率",
                         key=oid, month=month, blocking=True)
                self.platform_and_tax(o, oid, month, gross if gross is not None else 0, extra_basis={"deferred_fee_review":True})
            else:
                self.platform_and_tax(o, oid, month, gross)

    def verified_refunded_gross(self, order, stored, refund):
        """A full-refund mismatch needs actual receipt+refund+settlement proof.

        Buyer-payable values or line totals alone cannot increase revenue. This
        narrow correction changes only this new snapshot, never the old order.
        """
        if refund is None or refund <= stored:
            return stored, None
        oid = str(order.get("order_no") or order.get("id"))
        flows = [r for r in self.tables.get("alipay_flows", [])
            if str(r.get("platform_order_no") or "") == oid
            and ACCOUNT_ALIASES.get(r.get("account"), r.get("account")) == "企业号"
            and iso_day(self.cash_timestamp(r)) and iso_day(self.cash_timestamp(r)) <= self.as_of]
        paid = [r for r in flows if r.get("transaction_type") == "交易付款"
            and r.get("reconciliation_type") == "customer_payment"
            and self.amount(r, "amount", oid) == refund]
        returned = [r for r in flows if r.get("transaction_type") == "交易退款"
            and r.get("reconciliation_type") == "refund"
            and self.amount(r, "amount", oid) == -refund]
        if len(paid) != 1 or len(returned) != 1 or not paid[0].get("transaction_no") or paid[0]["transaction_no"] != returned[0].get("transaction_no"):
            return stored, None
        # Coupon advances/cofunding or additional customer receipts make gross
        # semantics ambiguous. They require explicit allocation, never guessing.
        for row in flows:
            if row["id"] in {paid[0]["id"], returned[0]["id"]}:
                continue
            if row.get("reconciliation_type") != "platform_fee" or "消费券" in str(row.get("remark") or ""):
                return stored, None
        statements = [r for r in self.tables.get("order_settlements", [])
            if str(r.get("order_no") or "") == oid and r.get("entry_type") == "交易付款"
            and str(self.settlement_timestamp(r)) == str(self.cash_timestamp(paid[0]))
            and self.amount(r, "income", oid) == refund and self.amount(r, "expense", oid) == 0]
        if len(statements) != 1:
            return stored, None
        evidence = {"basis": "exact_enterprise_receipt_full_refund_and_matching_settlement",
            "stored_paid_cents": stored, "verified_gross_cents": refund,
            "source_ids": [f"alipay_flows:{paid[0]['id']}", f"alipay_flows:{returned[0]['id']}",
                           f"order_settlements:{statements[0]['id']}"]}
        self.n["manual_decisions"].append({"order_id": oid, "decision": "verified_refunded_gross_overrides_legacy_paid",
            **evidence, "legacy_write": False})
        return refund, evidence

    def _record_order_rule(self, o, oid, gross, refund, system_mode, operands, reason, *, manual_mode=""):
        from app.services.unified_finance_order_rules import order_day_int
        label_parts = [str(o.get(k) or "").strip() for k in ("product_name", "sku", "sku_code") if str(o.get(k) or "").strip()]
        eff = manual_mode if manual_mode else system_mode
        margin_ref = int(self.margin_refund_by_oid.get(oid, 0))
        eff_ref = int(refund or 0)
        tb_ref = max(0, eff_ref - margin_ref)
        base_ops = {
            "原实付输入分": gross or 0,
            "原退款输入分": eff_ref,
            "商品规则已知": int(gross is not None or system_mode == "常规五分项"),
            "实收已知": int(gross is not None),
            "订单件数": positive_quantity(o.get("qty")) or 1,
            "样块标识": 0,
            "插座个数": 0,
            "原预估木作分": 0, "原预估配件分": 0, "原预估打包分": 0, "原预估物流分": 0, "原预估安装分": 0,
            "原整单预估分": 0, "五分项预估齐全": 1,
            "实账木作分": 0, "实账配件分": 0, "实账打包分": 0, "实账物流分": 0, "实账安装分": 0,
            "有木作实账": 0, "有配件实账": 0, "有打包实账": 0, "有物流实账": 0, "有安装实账": 0,
            "下单日整数": order_day_int(o.get("order_date")),
            "淘宝原表退款分": tb_ref,
            "保证金归位退款分": margin_ref,
            "表内原配件预估分": 0,
            "产品表床铺板分": 0,
            "已退子单预估分": 0,
            "凑价放大虚增分": 0,
        }
        base_ops.update(operands or {})
        if "表内原配件预估分" not in (operands or {}):
            base_ops["表内原配件预估分"] = int(base_ops.get("原预估配件分") or 0)
        self.n["order_rule_rows"].append({
            "order_id": oid,
            "product_label": " / ".join(dict.fromkeys(label_parts))[:120],
            "system_mode": system_mode,
            "manual_mode": manual_mode,
            "effective_mode": eff,
            "reason": reason,
            "operands": base_ops,
        })

    def manual_physical(self, o, oid, month, override, *, gross=None, refund=None):
        from app.services.unified_finance_order_rules import (
            BARTER_MARKER, REFUND_KEEP_COST_MARKERS, detect_primary_order_transfer,
            half_up_cents, is_sample_order, sample_blocks,
        )
        if gross is None and o.get("paid_amount") is not None:
            gross = self.amount(o, "paid_amount", oid)
        if refund is None and o.get("refund_amount") is not None:
            refund = self.amount(o, "refund_amount", oid)
        net_paid = None if gross is None else max(0, gross - (refund or 0))
        metadata = override["metadata"]
        if metadata.get("socket_addon_confirmed") or metadata.get("confirmed_socket_qty"):
            qty = positive_quantity(metadata.get("socket_qty") or metadata.get("confirmed_socket_qty"))
            unit = self.amount(metadata, "parts_unit_cost", oid)
            if unit is None:
                unit = self.amount(metadata, "confirmed_socket_unit_cost", oid)
            total = self.amount(metadata, "confirmed_socket_total", oid)
            freight = self.amount(metadata, "confirmed_socket_freight", oid)
            if freight is None:
                freight = self.amount(metadata, "freight_per_order", oid)
            if qty and unit is not None and unit >= 0 and (total is None or total == qty * unit):
                amount = qty * unit
                self.component(oid, month, "parts", amount, actual=amount,
                    evidence={"source": "orders.parts_override", "decision": "confirmed_socket"})
                self.component(oid, month, "logistics", freight,
                    source_basis={"field": "parts_override.confirmed_socket_freight/freight_per_order"})
                if unit == self.rule_params["插座单价分"] and (freight or 0) == self.rule_params["插座每单运费分"]:
                    self._record_order_rule(o, oid, gross, refund, "插座固定套餐",
                        {"插座个数": qty}, f"确认插座套餐：{qty}个，按原单明细核对参数")
                else:
                    self._record_order_rule(o, oid, gross, refund, "纯实账直取",
                        {"实账配件分": amount, "实账物流分": freight or 0, "有配件实账": 1, "有物流实账": 1},
                        "按已确认插座明细单价与运费直取")
                return True
            self.gap("invalid_confirmed_socket", "插座确认数据缺数量/单价或总额不相等", key=oid)
        note = " ".join(str(o.get(k) or "") for k in ("remark", "seller_memo"))
        full_note = " ".join(str(o.get(k) or "") for k in ("remark", "seller_memo", "buyer_message"))
        # Preserve already confirmed main/top-up ownership & re-orders.
        primary_transfer = detect_primary_order_transfer(o, oid, self.orders)
        parent_match = re.search(r"(?:成本(?:归|计入|已含在)|材料成本归|全部成本账单归入)(?:新|重拍|原)?(?:主订单|主单)\s*(\d{12,30})", note)
        incoming_match = re.search(
            r"(?:补差价订单|原退单|原单)\s*(\d{12,30}).*?(?:归|归入|→|->)\s*"
            r"(?:新|重拍|原)?(?:主订单|主单|重拍单)?\s*(\d{12,30})", note)
        incoming_transfer = bool(parent_match and incoming_match
            and parent_match.group(1) == incoming_match.group(2) == oid
            and incoming_match.group(1) != oid and incoming_match.group(1) in self.orders)
        has_positive_wood_bill = (self.amount(o, "actual_cost", oid) or 0) > 0 and "抵消" not in note
        if (not primary_transfer and not parent_match and "用户核定" in note
                and not re.search(r"关联主订单[：:]?\s*\d{12,30}",note)
                and all(marker in note for marker in cost_policy.SUPPLEMENT_ZERO)
                and not any((self.amount(o,field,oid) or 0)>0 for _,_,field in COMPONENTS)):
            self.component(oid,month,"transferred_product_cost",0,actual=0,
                evidence={"source_id":f"orders:{o.get('id')}", "decision":"confirmed_zero_supplement"})
            self.gap("supplement_parent_missing","已确认补差不另扣成本，缺明确主单号，未猜配",
                key=oid,month=month,blocking=False)
            self._record_order_rule(o,oid,gross,refund,"免商品本体",{},"已核定不重复扣费，主单号待补")
            return True
        if not incoming_transfer and (primary_transfer or parent_match) and not (
            cost_policy.historical_socket_quote(note)
        ):
            is_reorder = bool(re.search(r"(?:重拍为|重下新单|退款重拍成本归属)", note))
            has_comp_actuals = any((self.amount(o, field, oid) or 0) > 0 for _, _, field in COMPONENTS)
            if primary_transfer and not has_positive_wood_bill and (is_reorder or not has_comp_actuals):
                self.component(oid, month, "transferred_product_cost", 0, actual=0,
                    evidence={"source_id": f"orders:{o.get('id')}", "decision": "confirmed_cost_on_primary_order",
                              "primary_order_id": primary_transfer})
                self.n["manual_decisions"].append({"order_id": oid, "primary_order_id": primary_transfer,
                    "decision": "confirmed_cost_on_primary_order", "source_id": f"orders:{o.get('id')}"})
                self._record_order_rule(o, oid, gross, refund, "免商品本体", {},
                    f"补差/重拍单成本归主订单 {primary_transfer}")
                return True
            self.gap("primary_cost_transfer_conflict", "已有归主单说明与主单或实际费用不一致，保留费用待核", key=oid)

        if any(tok in note for tok in ("客户失联", "不生产", "未生产且不发货")) and self.amount(o, "theoretical_cost", oid) == 0:
            self.component(oid, month, "non_product_charge", 0, actual=0,
                evidence={"source_id": f"orders:{o.get('id')}", "decision": "confirmed_unproduced_zero_cost"})
            self._record_order_rule(o, oid, gross, refund, "免商品本体", {}, "人工确认客户失联/不生产，商品成本为0")
            return True

        if (
            gross is not None and gross > 0 and refund is not None
            and refund >= gross
            # 已发货的多子单退款没有回收入库证据，仍按原商品参数保留履约成本。
            and not (oid in getattr(self, "child_returns", {}) and o.get("ship_date"))
            and oid not in self.split_margin_orders
            and not parent_match
            and BARTER_MARKER not in note
            and not (str(o.get("sku") or "").strip() in CUSTOM_SPECS and "开始制作" in full_note and "抵消" not in note)
        ):
            sunk = {}
            for cat, _, af in COMPONENTS[2:]:
                v = self.amount(o, af, oid)
                if v is not None and v > 0:
                    sunk[cat] = v
            raw_wood_act = self.amount(o, "actual_cost", oid) or 0
            raw_parts_act = self.amount(o, "actual_parts", oid) or 0
            # A parts invoice is independent of the wood bill. Confirmed inbound
            # returns and documented transfers have already been handled above.
            parts_only = (not has_positive_wood_bill and raw_wood_act == 0 and raw_parts_act > 0
                          and "抵消" not in note and not is_sample_order(o, gross, self.rule_params))
            if has_positive_wood_bill or parts_only:
                w = raw_wood_act
                if not is_sample_order(o, gross, self.rule_params):
                    net_body, _, _ = self._register_return_disposal(
                        o, oid, month, gross, refund,
                        default_status="待处置压库中",
                        wood_cents=w,
                        parts_cents=raw_parts_act,
                        srv_breakdown=sunk,
                        has_wood_bill=has_positive_wood_bill,
                        source_state="仅有配件实账全退待核处置" if parts_only else "已出厂账全退待核处置",
                        treatment="已出工厂账单全额退款：自动记入退货实物处置台账，默认按参数表待处置比例保守计损（不虚加未发生配件/安装预估）",
                    )
                else:
                    net_body = w
                ops = {}
                w_loss = min(w, net_body)
                p_loss = max(0, net_body - w_loss) if raw_parts_act > 0 else 0
                if w_loss + p_loss < net_body:
                    w_loss = net_body
                if w_loss > 0:
                    self.component(oid, month, "wood", w_loss, actual=w_loss,
                        evidence={"source_id": f"orders:{o.get('id')}:actual_cost", "decision": "refunded_order_incurred_wood"})
                    ops["实账木作分"] = w_loss
                    ops["有木作实账"] = 1
                if p_loss > 0:
                    self.component(oid, month, "parts", p_loss, actual=p_loss,
                        evidence={"source_id": f"orders:{o.get('id')}:actual_parts", "decision": "refunded_order_incurred_parts"})
                    ops["实账配件分"] = p_loss
                    ops["有配件实账"] = 1
                for cat, val in sunk.items():
                    self.component(oid, month, cat, val, actual=val,
                        evidence={"source_id": f"orders:{o.get('id')}", "decision": "refunded_order_incurred_service"})
                    cn = {"packing": "打包", "logistics": "物流", "install": "安装"}[cat]
                    ops[f"实账{cn}分"] = val
                    ops[f"有{cn}实账"] = 1
                mode_name = "纯实账直取" if net_body > 0 else ("退货入库仅留实损" if sunk else "免商品本体")
                self._record_order_rule(o, oid, gross, refund, mode_name, ops, "全额退款但已发生工厂及履约实账（已同步退货实物处置台账）")
                return True
            if raw_wood_act > 0 and "抵消" in note and not is_sample_order(o, gross, self.rule_params):
                self._register_return_disposal(
                    o, oid, month, gross, refund,
                    default_status="已报废或抵厂拆料",
                    wood_cents=raw_wood_act,
                    parts_cents=0,
                    srv_breakdown=sunk,
                    has_wood_bill=False,
                    source_state="工厂货款已抵消",
                    treatment="已确认工厂货款全额抵消：商品本体净损0元，仅计已发生履约实损",
                    default_recovery_cents=raw_wood_act,
                )
            if (o.get("ship_date") and not raw_wood_act and not raw_parts_act
                    and not is_sample_order(o, gross, self.rule_params)
                    and "抵消" not in note and (self.amount(o, "theoretical_cost", oid) or 0) > 0):
                self.gap("shipped_refund_recovery_pending",
                         "全退订单有发货记录，缺商品处置及工厂费用凭证，保留已发生的履约费用",
                         key=oid, month=month, blocking=True,
                         action="核实是否回收、重售或工厂抵扣，未确认不标为无损失")
            if sunk:
                ops = {}
                for cat, val in sunk.items():
                    self.component(oid, month, cat, val, actual=val,
                        evidence={"source_id": f"orders:{o.get('id')}", "decision": "refunded_order_incurred_service"})
                    cn = {"packing": "打包", "logistics": "物流", "install": "安装"}[cat]
                    ops[f"实账{cn}分"] = val
                    ops[f"有{cn}实账"] = 1
                self._record_order_rule(o, oid, gross, refund, "退货入库仅留实损", ops, "全额退款免商品预估，仅留已发生履约实损")
                return True
            self.component(oid, month, "non_product_charge", 0, actual=0,
                evidence={"source_id": f"orders:{o.get('id')}", "decision": "full_refund_no_incurred_product_loss"})
            self._record_order_rule(o, oid, gross, refund, "免商品本体", {}, "全额退款，未找到商品实账；按现有证据处理，处置另核")
            return True

        if is_sample_order(o, gross, self.rule_params):
            blocks = sample_blocks(gross, positive_quantity(o.get("qty")), self.rule_params)
            w_val = self.rule_params["样块单块木作分"] * blocks
            pk_val = self.rule_params["样块每单打包分"]
            lg_val = self.rule_params["样块每单运费分"]
            self.component(oid, month, "wood", w_val,
                source_basis={"source": "order_rule_parameters", "decision": "sample_fixed_package", "blocks": blocks})
            self.component(oid, month, "packing", pk_val,
                source_basis={"source": "order_rule_parameters", "decision": "sample_fixed_package"})
            self.component(oid, month, "logistics", lg_val,
                source_basis={"source": "order_rule_parameters", "decision": "sample_fixed_package"})
            self._record_order_rule(o, oid, gross, refund, "样块固定套餐", {"样块标识": 1},
                f"样块固定套餐：{blocks}块，按参数预估木作、打包及运费")
            return True

        socket = re.search(r"用户确认.*?插座成本\s*(\d+(?:\.\d+)?)元.*?运费\s*(\d+(?:\.\d+)?)元.*?总成本\s*(\d+(?:\.\d+)?)元", note)
        if socket:
            parts, freight, total = [money_cents(socket.group(i)) for i in (1, 2, 3)]
            if (parts + freight == total == self.amount(o, "theoretical_cost", oid)
                    and parts == self.amount(o, "actual_parts", oid)
                    and freight == self.amount(o, "actual_logistics", oid)
                    and not any((self.amount(o, field, oid) or 0) > 0 for field in ("actual_cost", "actual_packing", "actual_install"))):
                for category, value in (("parts", parts), ("logistics", freight)):
                    self.component(oid, month, category, value, actual=value,
                        evidence={"source_id": f"orders:{o.get('id')}", "decision": "confirmed_socket_cost_and_saved_fields"})
                self._record_order_rule(o, oid, gross, refund, "纯实账直取",
                    {"实账配件分": parts, "实账物流分": freight, "有配件实账": 1, "有物流实账": 1},
                    "人工确认插座成本与运费")
                return True

        if cost_policy.historical_socket_quote(note):
            # A literal historical quote is evidence for this order only.
            p_val = money_cents(re.search(r"插座成本([0-9]+)元",note)[1])
            f_val = money_cents(re.search(r"快递([0-9]+)元",note)[1])
            self.component(oid, month, "parts", p_val, actual=p_val,
                evidence={"source_id": f"orders:{o.get('id')}", "decision": "confirmed_mixed_socket_55_8"})
            self.component(oid, month, "logistics", f_val, actual=f_val,
                evidence={"source_id": f"orders:{o.get('id')}", "decision": "confirmed_mixed_socket_55_8"})
            if (p_val,f_val)!=(self.rule_params["插座单价分"],self.rule_params["插座每单运费分"]):
                self._record_order_rule(o,oid,gross,refund,"纯实账直取",
                    {"实账配件分":p_val,"实账物流分":f_val,"有配件实账":1,"有物流实账":1},"按原单明确的插座及快递费用")
                return True
            self._record_order_rule(o, oid, gross, refund, "插座固定套餐", {"插座个数": 1},
                "人工确认混合补差仅追加1个插座(55元+8元运费)")
            return True

        from app.services.custom_order_reconcile_service import is_pure_socket_addon, socket_qty_explicit
        from app.services.unified_finance_order_rules import non_product_service_reason, resolve_pure_socket_package_qty
        sq = resolve_pure_socket_package_qty(full_note, gross, self.rule_params)
        if sq is not None:
            p_val = self.rule_params["插座单价分"] * sq
            f_val = self.rule_params["插座每单运费分"]
            self.component(oid, month, "parts", p_val,
                source_basis={"source_id": f"orders:{o.get('id')}", "decision": "pure_socket_addon_fixed", "qty": sq})
            self.component(oid, month, "logistics", f_val,
                source_basis={"source_id": f"orders:{o.get('id')}", "decision": "pure_socket_addon_fixed"})
            self._record_order_rule(o, oid, gross, refund, "插座固定套餐", {"插座个数": sq},
                f"纯插座追加：{sq}个，按参数预估配件及运费")
            return True

        match = re.search(r"纯材料费用.*?成本设置为\s*(\d+(?:\.\d+)?)", note)
        saved = self.amount(o, "theoretical_cost", oid)
        if match and not has_positive_wood_bill and saved == money_cents(match.group(1)):
            self.component(oid, month, "parts", saved, actual=saved,
                evidence={"source": "orders.remark+theoretical_cost", "decision": "confirmed_material_amount"})
            self._record_order_rule(o, oid, gross, refund, "纯实账直取",
                {"实账配件分": saved, "有配件实账": 1}, "人工确认纯材料固定金额")
            return True

        if "纯增加材料费用" in note and "80%" in note and not has_positive_wood_bill and net_paid is not None:
            mat_val = half_up_cents(net_paid * self.rule_params["纯材料比例百分数"], 100)
            self.component(oid, month, "parts", mat_val,
                source_basis={"source": "orders.remark", "decision": "pure_material_80_pct"})
            self._record_order_rule(o, oid, gross, refund, "纯材料比例80%", {},
                "人工确认纯增加材料费用按本批材料比例核算")
            return True

        if "追加小配件" in note and "85%" in note and net_paid is not None:
            sm_val = half_up_cents(net_paid * self.rule_params["片段与定制比例百分数"], 100)
            self.component(oid, month, "parts", sm_val,
                source_basis={"source": "orders.remark", "decision": "small_addon_85_pct"})
            self._record_order_rule(o, oid, gross, refund, "片段比例85%", {},
                "人工确认追加小配件按本批片段比例核算")
            return True

        reason = non_product_service_reason(o)
        if reason:
            if has_positive_wood_bill:
                ops = {}
                for cat, _, af in COMPONENTS:
                    av = self.amount(o, af, oid)
                    if av is not None and av > 0:
                        self.component(oid, month, cat, av, actual=av,
                            evidence={"source_id": f"orders:{o.get('id')}:{af}", "decision": "dedicated_link_real_production"})
                        cn = {"wood": "木作", "parts": "配件", "packing": "打包", "logistics": "物流", "install": "安装"}[cat]
                        ops[f"实账{cn}分"] = av
                        ops[f"有{cn}实账"] = 1
                self._record_order_rule(o, oid, gross, refund, "纯实账直取", ops, "专链/补拍但有真实工厂账单，按纯实账直取")
                return True
            if is_pure_socket_addon(full_note):
                sq = socket_qty_explicit(full_note) or 1
                p_val = self.rule_params["插座单价分"] * sq
                f_val = self.rule_params["插座每单运费分"]
                self.component(oid, month, "parts", p_val, actual=p_val,
                    evidence={"source_id": f"orders:{o.get('id')}", "decision": "dedicated_link_socket"})
                self.component(oid, month, "logistics", f_val, actual=f_val,
                    evidence={"source_id": f"orders:{o.get('id')}", "decision": "dedicated_link_socket"})
                self._record_order_rule(o, oid, gross, refund, "插座固定套餐", {"插座个数": sq}, "专链补拍纯插座")
                return True
            self.component(oid, month, "non_product_charge", 0, actual=0,
                evidence={"source_id": f"orders:{o.get('id')}",
                          "decision": "existing_non_product_rule_and_saved_zero", "rule": reason})
            self._record_order_rule(o, oid, gross, refund, "免商品本体", {}, f"非产品专链归零：{reason}")
            return True

        parts = self.amount(o, "actual_parts", oid)
        wood_est = self.amount(o, "wood_cost_est", oid)
        if (not has_positive_wood_bill and parts is not None and parts > 0
                and wood_est is not None and wood_est > 0 and gross is not None and 0 < gross < wood_est):
            ops = {}
            for category, field in (("parts", "actual_parts"), ("packing", "actual_packing"),
                                    ("logistics", "actual_logistics"), ("install", "actual_install")):
                value = self.amount(o, field, oid)
                if value is not None and value > 0:
                    self.component(oid, month, category, value, actual=value,
                        evidence={"source_id": f"orders:{o.get('id')}:{field}",
                                  "decision": "itemized_accessory_fragment_no_furniture_cost"})
                    cn = {"parts": "配件", "packing": "打包", "logistics": "物流", "install": "安装"}[category]
                    ops[f"实账{cn}分"] = value
                    ops[f"有{cn}实账"] = 1
            self._record_order_rule(o, oid, gross, refund, "纯实账直取", ops,
                "无工厂木作账单且实付低于整件木作预估，按已发生实配件及实际履约直取")
            return True
        return False

    def _resolve_suborder_and_qty_adjustments(
        self,
        o: dict[str, Any],
        oid: str,
        price: dict[str, Any],
        values: dict[str, int | None],
        *,
        gross: int | None,
        refund: int | None,
        actual_wood: int | None,
    ) -> tuple[dict[str, int | None], int, int]:
        """Return (adjusted_values, refunded_suborder_est_cents, qty_inflation_est_cents) driven by foundation_19."""
        from app.services.unified_finance_order_rules import (
            find_unique_amount_subset,
            is_unit_priced_custom_line,
        )
        out = dict(values)
        refunded_sub_est = 0
        qty_inflation_est = 0
        sub_on = int(self.rule_params["多子单退货剔除开关"]) == 1
        tol = int(self.rule_params["多子单退货容差分"])
        unit_max = int(self.rule_params["定制凑价单价阈值分"])

        raw_children = [
            r for r in self.tables.get("order_details", [])
            if str(r.get("order_no")) == oid and r.get("source") == "import"
            and r.get("sub_order_no") and str(r["sub_order_no"]) != oid
            and not r.get("bom_material_code")
        ]
        dedup_children = []
        seen_sub = set()
        for c in raw_children:
            sk = str(c["sub_order_no"])
            if sk not in seen_sub:
                seen_sub.add(sk)
                dedup_children.append(c)

        # 1. Multi-suborder partial-refund exclusion OR unpaid/dropped sub-order exclusion
        if sub_on and len(dedup_children) >= 2 and gross is not None and gross > 0:
            eff_ref = int(refund or 0)
            retained = None
            if 0 < eff_ref and eff_ref < gross:
                ref_subset = find_unique_amount_subset(dedup_children, eff_ref, tol)
                if ref_subset:
                    ref_subs = {str(x["sub_order_no"]) for x in ref_subset}
                    retained = [x for x in dedup_children if str(x["sub_order_no"]) not in ref_subs]
            elif eff_ref == 0:
                total_c = sum((money_cents(x.get("amount")) or 0) for x in dedup_children)
                if total_c > gross + tol:
                    paid_subset = find_unique_amount_subset(dedup_children, gross, tol)
                    if paid_subset:
                        retained = paid_subset

            if retained:
                ret_snaps = [
                    resolve_order_pricing(
                        {"order_no": str(c["sub_order_no"]), "sku_code": c.get("sku_code"),
                         "qty": c.get("qty"), "order_date": o.get("order_date")},
                        self.source, lineage_index=self.price_lineage,
                    )
                    for c in retained
                ]
                if all(
                    p["status"] in {"historical", "current_dated", "composed_children"}
                    and p["quantity"]
                    and all(p["unit_components_cents"].get(cat) is not None for cat in ("wood", "parts", "packing", "logistics", "install"))
                    for p in ret_snaps
                ):
                    ret_totals = {
                        cat: sum(int(p["unit_components_cents"][cat]) * int(p["quantity"]) for p in ret_snaps)
                        for cat in ("wood", "parts", "packing", "logistics", "install")
                    }
                    # Guard: never remove refunded sub-order estimate if actual factory bill exceeds retained wood
                    if (actual_wood or 0) <= ret_totals["wood"] + 20000:
                        prev_sum = sum(int(v or 0) for v in out.values())
                        new_sum = sum(ret_totals.values())
                        if prev_sum > new_sum:
                            refunded_sub_est = prev_sum - new_sum
                            out.update(ret_totals)

        # 2. Custom unit-pricing qty>=2 de-inflation on packing / logistics / install
        if unit_max > 0 and refunded_sub_est == 0:
            fo_qty_bills = [
                positive_quantity(r.get("qty")) or 1
                for r in self.factory.get(oid, [])
                if r.get("factory_bill_amount") is not None
            ]
            # Check multi-child where one child is a custom unit-priced line with qty >= 2
            if len(dedup_children) >= 2:
                inflated_custom = []
                for c in dedup_children:
                    cq = positive_quantity(c.get("qty")) or 1
                    camt = money_cents(c.get("amount")) or 0
                    if cq >= 2 and camt > 0 and (camt // cq) < unit_max and is_unit_priced_custom_line(
                        c.get("sku_code"), o.get("product_code"), c.get("sku_name")
                    ):
                        inflated_custom.append((c, cq))
                if inflated_custom and not fo_qty_bills:
                    # Estimate single-piece fulfillment for non-inflated standard siblings + 1 piece for each custom line
                    other_pack, other_log, other_inst = 0, 0, 0
                    valid_siblings = True
                    inflated_subs = {str(c["sub_order_no"]) for c, _ in inflated_custom}
                    for c in dedup_children:
                        if str(c["sub_order_no"]) in inflated_subs:
                            continue
                        sp = resolve_order_pricing(
                            {"order_no": str(c["sub_order_no"]), "sku_code": c.get("sku_code"),
                             "qty": c.get("qty"), "order_date": o.get("order_date")},
                            self.source, lineage_index=self.price_lineage,
                        )
                        if sp["status"] in {"historical", "current_dated"} and sp["quantity"]:
                            other_pack += int(sp["unit_components_cents"].get("packing") or 0) * int(sp["quantity"])
                            other_log += int(sp["unit_components_cents"].get("logistics") or 0) * int(sp["quantity"])
                            other_inst += int(sp["unit_components_cents"].get("install") or 0) * int(sp["quantity"])
                        else:
                            valid_siblings = False
                    if valid_siblings:
                        for cat, sib_v in (("packing", other_pack), ("logistics", other_log), ("install", other_inst)):
                            cur_v = out.get(cat)
                            if cur_v is not None and cur_v > sib_v:
                                rem = cur_v - sib_v
                                # Check if remainder was multiplied by custom qty
                                _, cq0 = inflated_custom[0]
                                if cq0 >= 2 and rem >= cq0 * 3000:
                                    one_unit = rem // cq0
                                    fixed_v = sib_v + one_unit
                                    qty_inflation_est += (cur_v - fixed_v)
                                    out[cat] = fixed_v
            else:
                oq = positive_quantity(o.get("qty")) or 1
                if (
                    oq >= 2
                    and gross is not None
                    and gross > 0
                    and (gross // oq) < unit_max
                    and is_unit_priced_custom_line(o.get("sku_code"), o.get("product_code"), o.get("sku"))
                    and (not fo_qty_bills or sum(fo_qty_bills) == 1)
                ):
                    for cat in ("packing", "logistics", "install"):
                        cur_v = out.get(cat)
                        if cur_v is not None and cur_v >= oq * 5000 and cur_v > (gross // 2):
                            one_unit = cur_v // oq
                            qty_inflation_est += (cur_v - one_unit)
                            out[cat] = one_unit

        return out, refunded_sub_est, qty_inflation_est

    def physical(self, o, oid, month, price, *, gross=None, refund=None):
        from app.services import sku_utils
        from app.services.unified_finance_order_rules import (
            bed_slat_component_cents,
            compute_bed_slat_deduction_cents,
            half_up_cents,
            is_custom_order_sku,
            order_day_int,
        )
        if gross is None and o.get("paid_amount") is not None:
            gross = self.amount(o, "paid_amount", oid)
            if refund is None:
                refund = self.amount(o, "refund_amount", oid)
            if gross is not None:
                gross, _ = self.verified_refunded_gross(o, gross, refund)
        net_paid = None if gross is None else max(0, gross - (refund or 0))
        values = {cat: self.amount(o, ef, oid) for cat, ef, _ in COMPONENTS}
        original_values = dict(values)
        # A generic custom SKU can arrive with is_custom=False and no product
        # code. Recover only its missing whole-order reserve, never old fields.
        if self.missing_custom_estimate(o, oid, month, price, values, gross=gross, refund=refund):
            return
        if not o.get("is_custom") and price["status"] in {"historical", "current_dated", "composed_children"} and price["quantity"]:
            for category in values:
                unit = price["unit_components_cents"].get(category)
                if unit is not None:
                    values[category] = unit * price["quantity"]
        elif not o.get("is_custom"):
            self.gap("historical_product_formula_unproven", "未找到可证明订单当日的产品成本版本，保留原有估值待补历史依据",
                     key=oid, action="按精确SKU补历史版本或确认订单原始成本；不使用现价改写旧单")
        actuals = {cat: self.amount(o, af, oid) for cat, _, af in COMPONENTS}
        saved = self.amount(o, "theoretical_cost", oid)
        overrides = normalize_parts_override(o.get("parts_override"))
        manual_parts_id, manual_parts_delta = None, 0
        if (positive_quantity(o.get('qty')) == 1 and not price.get('child_price_snapshots')
                and overrides['amounts_cents'] and not overrides['issues']
                and sum(overrides['amounts_cents'].values()) == original_values['parts']):
            total = original_values['parts']
            manual_parts_delta = total-values['parts'] if values['parts'] is not None else 0
            values['parts'] = total
            manual_parts_id = f'price:{oid}:manual_parts'
            operands = []
            version = _digest(o.get('parts_override'))
            common = {'order_id':oid, 'category':'parts', 'source_table':'orders.parts_override',
                      'source_version':version, 'effective_on':str(o.get('order_date') or '')[:10]}
            for name, value in sorted(overrides['amounts_cents'].items()):
                ident = manual_parts_id+':'+_digest(name)[:16]
                operands.append(ident)
                self.n['price_formula_rows'].append({**common, 'id':ident, 'unit_amount_cents':value,
                    'quantity_numerator':1, 'quantity_denominator':1, 'amount_cents':value,
                    'operand_ids':[], 'formula_description':'本单已保存配件明细：'+name})
            self.n['price_formula_rows'].append({**common, 'id':manual_parts_id,
                'operand_ids':operands, 'amount_cents':total,
                'formula_description':'本单配件明细加总；与已保存预估一致，保留预估性质'})
        confirmed_parts = (overrides["metadata"].get("parts_total_confirmed") is True
            and bool(overrides["amounts_cents"])
            and sum(overrides["amounts_cents"].values()) == actuals["parts"])
        bills = [r for r in self.factory[oid] if r.get("factory_bill_amount") is not None]
        bill_amounts = [self.amount(r, "factory_bill_amount", f"factory:{r.get('id')}") for r in bills]
        bill_qty = [positive_quantity(r.get("qty")) for r in bills]
        order_qty = price.get("item_quantity") or positive_quantity(o.get("qty"))
        verified_wood = (bool(bills) and all(v is not None for v in bill_amounts)
            and sum(bill_amounts) == actuals["wood"] and order_qty is not None
            and all(q is not None for q in bill_qty) and sum(bill_qty) == order_qty)
        has_wood_bill = verified_wood or ((actuals["wood"] or 0) > 0)
        if values["wood"] is None and actuals["wood"] is not None:
            values["wood"] = actuals["wood"]

        values, refunded_sub_est, qty_inflation_est = self._resolve_suborder_and_qty_adjustments(
            o, oid, price, values, gross=gross, refund=refund, actual_wood=actuals["wood"]
        )
        raw_parts_before_slat = int(values["parts"] or 0) if values.get("parts") is not None else 0
        slat_cents = bed_slat_component_cents(o.get("sku_code"), values.get("parts"), self.board_rows)
        if slat_cents is None:
            self.gap("bed_board_source_missing", "床铺板缺少唯一可用的同编码产品金额，未抵扣配件预估",
                     key=oid, month=month, blocking=False)
            slat_cents = 0
        day_i = order_day_int(o.get("order_date"))
        eff_wood_act = actuals["wood"] if (has_wood_bill and actuals["wood"] is not None) else None
        slat_deduction = compute_bed_slat_deduction_cents(
            day_i, slat_cents, raw_parts_before_slat, eff_wood_act, confirmed_parts, self.rule_params
        )
        if slat_deduction > 0 and values.get("parts") is not None:
            values["parts"] = max(0, int(values["parts"]) - slat_deduction)

        # Small custom shelf/part orders (<= 小额片段阈值分, e.g. 200 CNY shelf) with real wood bill
        # must not inherit whole-cabinet 750 CNY trunk-freight/packing/install estimates
        is_custom_sku_early = is_custom_order_sku(o.get("sku_code"), o.get("product_code"))
        if (
            is_custom_sku_early
            and has_wood_bill
            and gross is not None
            and 0 < gross <= self.rule_params["小额片段阈值分"]
            and (actuals["wood"] or 0) <= gross
        ):
            ops_small = {
                "表内原配件预估分": raw_parts_before_slat,
                "产品表床铺板分": slat_cents,
                "已退子单预估分": refunded_sub_est,
                "凑价放大虚增分": qty_inflation_est,
            }
            for cat, _, af in COMPONENTS:
                av = actuals[cat]
                if av is not None and av > 0:
                    self.component(oid, month, cat, av, actual=av,
                        evidence={"source_id": f"orders:{o.get('id')}:{af}", "decision": "small_custom_accessory_actual_only"})
                    cn_s = {"wood": "木作", "parts": "配件", "packing": "打包", "logistics": "物流", "install": "安装"}[cat]
                    ops_small[f"实账{cn_s}分"] = av
                    ops_small[f"有{cn_s}分" if False else f"有{cn_s}实账"] = 1
            self._record_order_rule(o, oid, gross, refund, "纯实账直取", ops_small,
                "小额定制配件单已有真实工厂木作账单，按纯实账直取免套整柜运费模板")
            return

        extra_audit_ops = {
            "表内原配件预估分": raw_parts_before_slat,
            "产品表床铺板分": slat_cents,
            "已退子单预估分": refunded_sub_est,
            "凑价放大虚增分": qty_inflation_est,
        }
        if (any(v is None for v in values.values()) and not has_wood_bill and not any(actuals.values())
                and not refund and not overrides["amounts_cents"] and not qty_inflation_est and not refunded_sub_est):
            from app.services.unified_finance_pricing import composite_reserve
            peer = composite_reserve(o, price, self.tables)
            if peer and peer["amount_cents"] >= sum(v or 0 for v in values.values()):
                reserve = peer["amount_cents"]
                key = f"order:{oid}:unallocated_product_cost"
                self.component(oid,month,"unallocated_product_cost",reserve,reserve=reserve,key=key,source_basis=peer)
                self.gap("composite_peer_estimate","同编码同规格旧单一致价加外购整件，仅作暂估，缺订单当日产品版本",
                         key=oid,component=key,month=month,reserve=reserve,blocking=True)
                self._record_order_rule(o,oid,gross,refund,"常规五分项",
                    {**extra_audit_ops,"五分项预估齐全":0,"原整单预估分":reserve},"同规格旧单与外购整件合计，仅暂估")
                return
        known_est_sum = sum(v for v in values.values() if v is not None and v >= 0)
        whole_ref_est = known_est_sum if (refunded_sub_est > 0 or qty_inflation_est > 0) else max(saved or 0, known_est_sum)
        if (
            not has_wood_bill
            and net_paid is not None
            and net_paid > 0
            and whole_ref_est > 0
            and (
                (net_paid <= self.rule_params["小额片段阈值分"] and net_paid < whole_ref_est)
                or (net_paid * 100 < whole_ref_est * self.rule_params["片段成本占比百分数"])
            )
        ):
            frag_cost = half_up_cents(net_paid * self.rule_params["片段与定制比例百分数"], 100)
            self.component(oid, month, "unallocated_product_cost", frag_cost,
                source_basis={"rule": "fragment_ratio_85_v1", "net_paid_cents": net_paid,
                              "whole_reference_estimate_cents": whole_ref_est,
                              "formula_description": "无工厂账单小额补差/差价片段：净实收×参数比例"})
            cn_map = {"wood": "木作", "parts": "配件", "packing": "打包", "logistics": "物流", "install": "安装"}
            ops = {**extra_audit_ops, **{f"原预估{cn_map[k]}分": (values[k] or 0) for k in cn_map}}
            ops["五分项预估齐全"] = int(all(v is not None for v in values.values()))
            ops["原整单预估分"] = whole_ref_est
            self._record_order_rule(o, oid, gross, refund, "片段比例85%", ops,
                "低于参数门槛且无工厂账单，按片段比例核算")
            return

        if any(v is None for v in values.values()) and saved is not None and saved > 0:
            from app.services.unified_finance_order_rules import is_custom_order_sku
            known = sum(v for v in values.values() if v is not None and v >= 0)
            eff_saved = max(0, saved - refunded_sub_est - qty_inflation_est) if (refunded_sub_est > 0 or qty_inflation_est > 0) else saved
            reserve = known if (refunded_sub_est > 0 or qty_inflation_est > 0) and known > 0 else max(eff_saved, known)
            is_custom_sku_unsplit = is_custom_order_sku(o.get("sku_code"), o.get("product_code"))
            custom_v2_on = cost_policy.custom_floor_enabled(self.settings)
            skip_unsplit_floor = (has_wood_bill and actuals["parts"] is not None) or (
                custom_v2_on and has_wood_bill and (original_values.get("parts") or 0) > 0
            )
            if (
                is_custom_sku_unsplit
                and not skip_unsplit_floor
                and net_paid is not None
                and net_paid >= self.rule_params["定制兜底起算分"]
            ):
                floor_target = half_up_cents(net_paid * self.rule_params["片段与定制比例百分数"], 100)
                if reserve < floor_target:
                    self.component(oid, month, "unallocated_product_cost", floor_target, reserve=floor_target,
                        source_basis={"rule": "custom_floor_85_v1", "field": "orders.theoretical_cost",
                                      "stored_components_cents": values, "net_paid_cents": net_paid,
                                      "base_reserve_cents": reserve, "floor_target_cents": floor_target,
                                      "missing_components": [k for k, v in values.items() if v is None]})
                    self._record_order_rule(o, oid, gross, refund, "定制兜底85%",
                        {**extra_audit_ops, "五分项预估齐全": 0, "原整单预估分": reserve},
                        "定制大单五分项缺失且原估值低于定制底线，按本批参数补齐")
                    return
            self.component(oid, month, "unallocated_product_cost", eff_saved, reserve=reserve,
                source_basis={"field": "orders.theoretical_cost", "stored_components_cents": values,
                              "missing_components": [k for k, v in values.items() if v is None]})
            self.gap("legacy_cost_unsplit", "原总估值不能可靠拆分；保留整项与已知分项较大额，不重复相加",
                     key=oid, reserve=reserve, component=f"order:{oid}:unallocated_product_cost")
            self._record_order_rule(o, oid, gross, refund, "常规五分项",
                {**extra_audit_ops, "五分项预估齐全": 0, "原整单预估分": reserve}, "五分项预估不完整，保留整项与已知分项较大额")
            return
        product_whole = price["unit_components_cents"].get("physical")
        extra_formula_adj = 0
        if (not o.get("is_custom") and price["status"] in {"historical", "current_dated", "composed_children"}
                and product_whole is not None and price["quantity"] and all(v is not None for v in values.values())
                and refunded_sub_est == 0 and qty_inflation_est == 0 and slat_deduction == 0):
            computed = sum(values.values())
            reference = product_whole * price["quantity"] + manual_parts_delta
            if reference != computed:
                cid = f"order:{oid}:product_formula_adjustment"
                if reference > computed:
                    extra_formula_adj = reference - computed
                    self.component(oid, month, "product_formula_adjustment", reference - computed,
                        reserve=reference - computed, key=cid,
                        source_basis={"price_version": price["version_id"],
                                      "historical_total_cents": product_whole * price["quantity"],
                                      **({"manual_parts_adjustment_cents": manual_parts_delta,
                                          "effective_total_cents": reference} if manual_parts_delta else {}),
                                      "component_sum_cents": computed, "management_reserve": True})
                self.gap("historical_product_formula_difference", "历史产品总额与五分项不一致，保留较大额并核查原版本",
                    key=oid, reserve=reference - computed if reference > computed else None,
                    component=cid if reference > computed else None)
        cn_map = {"wood": "木作", "parts": "配件", "packing": "打包", "logistics": "物流", "install": "安装"}
        rule_ops = dict(extra_audit_ops)
        standard_sum = extra_formula_adj
        for category, ef, af in COMPONENTS:
            estimate, actual = values[category], actuals[category]
            if estimate is None and price["status"] in {"historical", "current_dated", "composed_children"} and not o.get("is_custom"):
                unit = price["unit_components_cents"].get(category)
                qty = price["quantity"]
                if unit is not None and qty is not None:
                    estimate = unit * qty
            confirmed = (category == "wood" and verified_wood) or (category == "parts" and confirmed_parts)
            evidence = {"source": "factory_orders" if category == "wood" else "orders.parts_override",
                        "source_ids": [str(b.get("id")) for b in bills] if category == "wood" else [oid]}
            if category in {"packing", "logistics", "install"}:
                from app.services.unified_finance_settlement_evidence import verified_service_actual, confirmed_service_payment
                service_evidence = verified_service_actual(self.service_bill_index, oid, category, actual)
                if not service_evidence and (oid, category) not in self.service_holds:
                    service_evidence = confirmed_service_payment(self.tables, o, category, actual, self.as_of)
                if service_evidence:
                    confirmed, evidence = True, service_evidence
            candidates = [v for v in (estimate, actual) if v is not None and v >= 0]
            reserve = max(candidates) if candidates else None
            if category == "parts" and not confirmed and estimate is not None:
                reserve = estimate
            comp_effective = actual if confirmed else reserve
            standard_sum += comp_effective or 0
            cn = cn_map[category]
            rule_ops[f"原预估{cn}分"] = estimate if estimate is not None else (reserve or 0)
            if confirmed and actual is not None:
                rule_ops[f"实账{cn}分"] = actual
                rule_ops[f"有{cn}实账"] = 1
            elif comp_effective is not None and estimate is not None and comp_effective != estimate:
                rule_ops[f"实账{cn}分"] = comp_effective
                rule_ops[f"有{cn}实账"] = 1
            self.component(oid, month, category, estimate, reserve=reserve,
                           actual=actual if confirmed else None, evidence=evidence if confirmed else None,
                           source_basis={"estimate_field": ef, "actual_field": af,
                                         "actual_candidate_cents": actual, "price_version": price["version_id"],
                                         "stored_estimate_cents": original_values[category],
                                         "estimate_formula_id": manual_parts_id if category == 'parts' and manual_parts_id else f"price:{oid}:{category}" if
                                             price["status"] in {"historical", "current_dated", "composed_children"}
                                             and not o.get("is_custom") and price["quantity"]
                                             and price["unit_components_cents"].get(category) is not None
                                             and estimate == price["unit_components_cents"][category] * price["quantity"] else None})
            if actual is not None and not confirmed:
                self.n["actual_cost_evidence"].append({"order_id": oid, "category": category,
                    "amount_cents": actual, "source_id": f"orders:{o.get('id')}:{af}",
                    "coverage_confirmed": False, "payment_confirmed": False})

        if extra_formula_adj > 0:
            rule_ops["五分项预估齐全"] = 0
            rule_ops["原整单预估分"] = standard_sum

        from app.services.unified_finance_order_rules import is_custom_order_sku
        is_custom_sku = is_custom_order_sku(o.get("sku_code"), o.get("product_code"))
        is_floor_eligible = is_custom_sku or (
            bool(o.get("is_custom")) and has_wood_bill and (original_values.get("parts") or 0) <= 0
        )
        custom_v2_on = cost_policy.custom_floor_enabled(self.settings)
        skip_floor = (has_wood_bill and actuals["parts"] is not None) or (
            custom_v2_on and has_wood_bill and (original_values.get("parts") or 0) > 0
        )
        if (
            is_floor_eligible
            and not skip_floor
            and net_paid is not None
            and net_paid >= self.rule_params["定制兜底起算分"]
            and standard_sum > 0
        ):
            floor_target = half_up_cents(net_paid * self.rule_params["片段与定制比例百分数"], 100)
            if standard_sum < floor_target:
                diff = floor_target - standard_sum
                self.component(oid, month, "unallocated_product_cost", diff,
                    key=f"order:{oid}:custom_floor_adjustment",
                    source_basis={"rule": "custom_floor_85_v1", "net_paid_cents": net_paid,
                                  "base_component_sum_cents": standard_sum, "floor_target_cents": floor_target})
                self._record_order_rule(o, oid, gross, refund, "定制兜底85%", rule_ops,
                    "定制大单五分项合计低于定制底线，按本批参数补齐")
                return

        self._record_order_rule(o, oid, gross, refund, "常规五分项", rule_ops,
            "常规五分项逐项计价（已结清实账替换对应预估）")

    def missing_custom_estimate(self, o, oid, month, price, values, *, gross=None, refund=None):
        from app.services.unified_finance_custom_estimate import missing_custom_formula
        children = [r for r in self.tables.get('order_details', [])
                    if str(r.get('order_no')) == oid and r.get('source') == 'import'
                    and not r.get('bom_material_code')]
        from app.services.unified_finance_custom_estimate import closed_custom_input
        resolved = closed_custom_input(o, children, price)
        if resolved is None or (resolved is not o and refund):
            return False
        formula = missing_custom_formula(resolved, oid, month, price, values, self.rule_params)
        if formula is None:
            return False
        actuals = {cat: self.amount(o, af, oid) for cat, _, af in COMPONENTS}
        # The 85% estimate includes ALL physical costs. Partial actuals do not
        # prove which share they replace; retain the larger whole, never add it.
        known = sum(max([v for v in (values[cat], actuals[cat])
                         if v is not None and v >= 0], default=0) for cat in values)
        amount = formula['amount_cents']
        normalized_order = next(row for row in self.n['orders'] if row['id'] == oid)
        normalized_order.update(is_custom=True, custom_identity_basis='orders.sku')
        self.n['price_formula_rows'].append(formula)
        self.component(oid, month, 'unallocated_product_cost', amount,
            reserve=max(amount, known), source_basis={
                'rule': formula['source_version'], 'estimate_formula_id': formula['id'],
                'formula_description': formula['formula_description'],
                'scope': '整单商品、配件、打包、物流、安装；税费和平台费另计',
                'paid_amount_cents': formula['unit_amount_cents'],
                'stored_components_cents': values, 'actual_candidates_cents': actuals,
                'source_id': f"orders:{o.get('id')}", 'estimated_not_actual': True})
        self.n['manual_decisions'].append({'order_id': oid,
            'decision': 'existing_custom_rule_missing_cost',
            'formula_id': formula['id'], 'original_is_custom': bool(o.get('is_custom')),
            'source_id': f"orders:{o.get('id')}"})
        for category, _, field in COMPONENTS:
            if actuals[category] is not None:
                self.n['actual_cost_evidence'].append({'order_id': oid, 'category': category,
                    'amount_cents': actuals[category], 'source_id': f"orders:{o.get('id')}:{field}",
                    'coverage_confirmed': False, 'payment_confirmed': False})
        self.gap('custom_estimate_unsplit',
            '已按原定制规则计入整单预估；分项实账须明确覆盖范围后替换，不另加一遍',
            key=oid, reserve=max(amount, known), component=f'order:{oid}:unallocated_product_cost',
            action='保留整单预估，按对应订单及费用范围核实后覆盖')
        eff_total = max(amount, known)
        eff_gross = gross if gross is not None else formula['unit_amount_cents']
        eff_ref = int(refund or 0)
        if eff_gross > 0 and eff_ref >= eff_gross:
            net_body, _, _ = self._register_return_disposal(
                o, oid, month, eff_gross, eff_ref,
                default_status="待处置压库中",
                wood_cents=eff_total,
                parts_cents=0,
                srv_breakdown={},
                has_wood_bill=bool((actuals.get("wood") or 0) > 0),
                source_state="定制备注开始制作全退待核",
                treatment="通用定制单备注开始制作且全额退款：同步进入退货实物处置台账，核实未产或重售可在台账冲回",
            )
            rec=self.n["return_disposals"][-1]
            if not rec["has_wood_bill"]:
                rec["basis_estimate_cents"]=eff_total
                rec["wood_actual_cents"]=None
                rec["treatment"]="全额退款，生产状态和工厂实付待核。按参数比例预留，核实未产、回收或另售后冲回。"
                self.gap("custom_return_production_pending","全额退款，商品本体仅预留、未证实工厂付款",
                         key=oid,month=month,reserve=net_body,blocking=True,
                         action="核对是否生产、入库或重售。按处置记录冲回，不重复计费。")
                # Keep the existing component identity and never recast a reserve as paid.
                if net_body!=eff_total:
                    part=self.components_by_id[f"order:{oid}:unallocated_product_cost"]
                    part.update(estimate_cents=net_body,conservative_cents=net_body)
                    part["source_basis"].pop("estimate_formula_id",None)
                    part["source_basis"]["return_ledger"]=oid
                    eff_total=net_body
        if eff_total > amount or eff_ref > 0:
            self._record_order_rule(o, oid, eff_gross, eff_ref,
                "常规五分项", {"五分项预估齐全": 0, "原整单预估分": eff_total},
                formula['formula_description'])
        else:
            self._record_order_rule(o, oid, formula['unit_amount_cents'], 0,
                "片段比例85%", {"五分项预估齐全": 0, "原整单预估分": amount},
                formula['formula_description'])
        return True

    def platform_and_tax(self, o, oid, month, gross, *, period_key=None, extra_basis=None,
                         categories=('platform', 'tax')):
        from decimal import Decimal, ROUND_HALF_UP
        state = o.get("platform_field_state") or {}
        window=self.coupon_window(o)
        for category, rate_key in cost_policy.RATE_KEYS.items():
            if category not in categories:
                continue
            try:
                rate = Decimal(str(cost_policy.setting(self.settings,rate_key)))
                if category == "platform" and o.get("platform")=="小红书":
                    rate=Decimal(0)
                elif category == "platform":
                    start = iso_day(cost_policy.setting(self.settings,"fin_platform_activity_since"))
                    end = iso_day(cost_policy.setting(self.settings,"fin_platform_activity_until"))
                    if window:
                        rate += Decimal(str(window['estimate_rate']))
                    elif start and end and start <= iso_day(o["order_date"]) <= end:
                        rate += Decimal(str(cost_policy.setting(self.settings,"fin_platform_activity_rate")))
                if not rate.is_finite() or not 0 <= rate <= 1:
                    raise ValueError("invalid rate")
                # Refunds reduce the estimated selling base. Any real fee kept
                # by the platform remains separate statement evidence below.
                eff_refund_base = self.effective_refund_by_oid.get(oid, self.amount(o, 'refund_amount', oid) or 0)
                fee_base = max(0, gross - eff_refund_base)
                estimate = int((Decimal(fee_base) * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            except Exception:
                estimate = None
                self.gap("missing_fee_base" if gross is None else "invalid_fee_rate",
                         "订单收入待补，按收入计算的费用保留待核" if gross is None else "费率缺失或无效",
                         key=f"{oid}:{category}", blocking=True, month=month)
            actual = self.amount(o, "platform_fee" if category == "platform" else "tax", oid)
            confirmed = category == "platform" and state.get("platform_fee_basis") == "confirmed_amount"
            basis = {"rate_key": rate_key, "gross_cents": gross, "actual_candidate_cents": actual,
                    **({'coupon_policy_id':self.coupon_policy['id'],'coupon_window':copy.deepcopy(window)}
                       if window and category=='platform' else {}), **(extra_basis or {})}
            if (period_key or self.master is not None) and estimate is not None:
                # Feishu multiplies the original net amount by the exact ratio.
                # The Python value is the independent compare target only.
                numerator, denominator = rate.as_integer_ratio()
                scope_key = period_key or f'order:{oid}'
                formula_id = f'{scope_key}:{category}:formula'
                base_label = '原费用记录金额' if basis.get('tax_base_source_field') else '原订单净金额'
                suffix = '；本金不计营业收入' if period_key else '；飞书总表费率，实账按凭证替换'
                fee_label = '平台' if category == 'platform' else '税'
                self.n['price_formula_rows'].append({'id': formula_id, 'order_id': oid,
                    'component_id': f'{scope_key}:{category}', 'month': month, 'category': category,
                    'unit_amount_cents': fee_base if numerator else 0,
                    'quantity_numerator': numerator or 1, 'quantity_denominator': denominator,
                    'amount_cents': estimate, 'source_version': 'existing_platform_tax_rate_v1',
                    'formula_description': f'{base_label}×原{fee_label}费率{rate*100:g}%{suffix}',
                    'effective_on': iso_day(o.get('order_date'))})
                basis['estimate_formula_id'] = formula_id
            self.component(None if period_key else oid, month, category, estimate,
                reserve=max(v for v in (estimate, actual) if v is not None) if estimate is not None or actual is not None else None,
                actual=actual if confirmed else None,
                evidence={"source": "orders.platform_field_state", "basis": "confirmed_amount"} if confirmed else None,
                source_basis=basis, key=f'{period_key}:{category}' if period_key else None)

    def normalize_fixed(self):
        try:
            items = json.loads(self.settings.get("fin_fixed_cost_items") or "[]")
            if not isinstance(items, list):
                raise ValueError("fixed expenses must be a list")
        except (ValueError, TypeError):
            items = []
            self.gap("invalid_fixed_expenses", "固定费用配置无法解析", blocking=True)
        current_rules = []
        for index, row in enumerate(items):
            if not isinstance(row, dict) or row.get("active") is False:
                continue
            if row.get("period") not in {"yearly", "monthly"}:
                self.gap("invalid_fixed_period", "固定费用周期不是明确的按年/按月，不能擅自按月重复计费",
                         key=str(index), blocking=True)
                continue
            amount = self.amount(row, "amount", f"fixed:{index}")
            if amount is None:
                self.gap("missing_fixed_amount", "固定费用缺金额", key=str(index), blocking=True)
                continue
            current_rules.append({"id": f"fixed-rule:{index}", "category": row.get("name") or "固定费用",
                "amount_cents": amount, "period": row["period"],
                "effective_from": f"{self.history_start_year}-01", "effective_until": None,
                "source_setting": "fin_fixed_cost_items", "source_index": index})
        configuration = {"fin_fixed_cost_items": items,
            "fin_outsourcing_monthly": self.settings.get("fin_outsourcing_monthly")}
        fingerprint = _digest(configuration)
        salaries = self.tables.get("staff_salaries", [])
        if not salaries and self.settings.get("fin_outsourcing_monthly") is not None:
            value = self.amount({"amount": self.settings["fin_outsourcing_monthly"]}, "amount", "salary-fallback")
            if value is not None:
                current_rules.append({"id": "salary-configured-reserve", "category": "人工费用",
                    "amount_cents": value, "period": "monthly", "effective_from": f"{self.history_start_year}-01",
                    "effective_until": None, "source_setting": "fin_outsourcing_monthly", "source_index": 0})
        rules = self.supplied_fixed_rules
        if rules is None:
            rules = {"schema": "fixed-cost-rules.v1", "history_start_year": self.history_start_year,
                "configuration_fingerprint": fingerprint, "rules": current_rules}
        if not isinstance(rules, dict) or rules.get("schema") != "fixed-cost-rules.v1" or type(rules.get("history_start_year")) is not int:
            raise ValueError("invalid_fixed_cost_rules_schema")
        if rules["history_start_year"] != self.history_start_year:
            raise ValueError("fixed_cost_rules_history_start_mismatch")
        if not isinstance(rules.get("configuration_fingerprint"), str) or not re.fullmatch(r"[0-9a-f]{64}", rules["configuration_fingerprint"]):
            raise ValueError("invalid_fixed_cost_configuration_fingerprint")
        if not isinstance(rules.get("rules"), list):
            raise ValueError("invalid_fixed_cost_rule_list")
        seen, by_source = set(), defaultdict(list)
        for rule in rules["rules"]:
            if not isinstance(rule, dict) or not isinstance(rule.get("id"), str) or not rule["id"] or rule["id"] in seen:
                raise ValueError("invalid_or_duplicate_fixed_cost_rule_identity")
            seen.add(rule["id"])
            if type(rule.get("amount_cents")) is not int or not 0 <= rule["amount_cents"] <= (1 << 53) - 1:
                raise ValueError("invalid_fixed_cost_rule_amount")
            if rule.get("period") not in {"yearly", "monthly"} or not isinstance(rule.get("category"), str) or not rule["category"].strip():
                raise ValueError("invalid_fixed_cost_rule_category_or_period")
            first, last = rule.get("effective_from"), rule.get("effective_until")
            if not isinstance(first, str) or not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", first):
                raise ValueError("invalid_fixed_cost_rule_start")
            if last is not None and (not isinstance(last, str) or not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", last) or last < first):
                raise ValueError("invalid_fixed_cost_rule_end")
            if first < f"{self.history_start_year}-01":
                raise ValueError("fixed_cost_rule_before_verified_history")
            if rule.get("source_setting") not in {"fin_fixed_cost_items", "fin_outsourcing_monthly"} or type(rule.get("source_index")) is not int or rule["source_index"] < 0:
                raise ValueError("invalid_fixed_cost_rule_source")
            by_source[(rule["source_setting"], rule["source_index"])].append(rule)
        for versions in by_source.values():
            versions.sort(key=lambda rule: rule["effective_from"])
            for previous, following in zip(versions, versions[1:]):
                if previous.get("effective_until") is None or previous["effective_until"] >= following["effective_from"]:
                    raise ValueError("overlapping_fixed_cost_rule_versions")
        version = _digest(rules["rules"])
        if rules.get("rules_version") not in (None, version):
            raise ValueError("fixed_cost_rules_version_mismatch")
        self.fixed_cost_rules = {**copy.deepcopy(rules), "rules_version": version}
        if rules["configuration_fingerprint"] != fingerprint:
            self.gap("fixed_cost_configuration_changed", "当前固定费用设置已改变，但新生效范围尚未确认；沿用已保存版本，不追溯覆盖旧账期",
                key=version, blocking=True, action="以明确生效月份新增规则版本，保留原版本和原金额")
        active_rules = rules["rules"]
        if self.master is not None:
            if (self.master["source"]["rent"] != version or len(active_rules) != 1 or
                    active_rules[0]["category"] != "房租" or active_rules[0]["period"] != "yearly"
                    or self.master["rent_start"][-2:] != "01"
                    or self.master["rent_start"][:4] < str(self.history_start_year)):
                raise ValueError("租赁凭证或适用期变化，需要核对总表")
            active_rules = [dict(active_rules[0], amount_cents=self.master["rent"],
                                 effective_from=self.master["rent_start"][:7])]
            version = _digest(active_rules)
        for rule in active_rules:
            first, last = rule["effective_from"], min(rule.get("effective_until") or self.as_of[:7], self.as_of[:7])
            if first > last:
                continue
            # A salary fallback stops when real salary records exist. Its old
            # amount is never silently duplicated with personnel obligations.
            if rule["source_setting"] == "fin_outsourcing_monthly" and salaries:
                self.gap("salary_rule_requires_transition", "已存在人员费用记录，原配置工资规则需明确终止月份，未重复新增配置工资",
                    key=rule["id"], blocking=True)
                continue
            for expense_year in range(int(first[:4]), int(last[:4]) + 1):
                start, end = f"{expense_year}-01", f"{expense_year}-12"
                self.n["fixed_expenses"].append({"id": f"fixed:{expense_year}:{rule['id']}",
                    "start_month": start, "end_month": end,
                    "active_from_month": max(start, first), "active_until_month": min(end, last),
                    "frequency": "total" if rule["period"] == "yearly" else "monthly",
                    "amount_cents": rule["amount_cents"], "category": rule["category"],
                    "source": f"system_settings.{rule['source_setting']}", "rule_id": rule["id"], "rule_version": version})
        for row in salaries:
            start = iso_day(row.get("active_from"))
            end = iso_day(row.get("active_to"))
            amount = self.amount(row, "monthly_cost", f"salary:{row.get('id')}")
            if not start or amount is None:
                self.gap("salary_basis_missing", "人员费用缺生效日期或金额", key=str(row.get("id")), blocking=True)
                continue
            first = max(start[:7], f"{self.history_start_year}-01")
            last = min(end[:7] if end else self.as_of[:7], self.as_of[:7])
            if first > last:
                continue
            self.n["fixed_expenses"].append({"id": f"salary:{row.get('id')}",
                "start_month": first, "end_month": last,
                "frequency": "monthly", "amount_cents": amount, "category": "人工费用",
                "source": f"staff_salaries:{row.get('id')}"})

    def transfer_mirrors(self):
        return transfer_pairs(self.tables.get("alipay_flows", []), self.as_of,
            self.cash_timestamp, self.cash_direction_overrides, self.cash_date_overrides, self.gap)

    def normalize_cash(self):
        from app.services.unified_finance_classification import RULES, rule_for, voucher_budget_label
        from app.services.promotion_statement import windows, posted_scope
        balances = defaultdict(list)
        posted = windows(self.source.get("promotion_statement_evidence", {}),
                         self.tables.get("account_balances", []), self.tables.get("promotion_flows", []))
        for row in self.tables.get("account_balances", []):
            account = ACCOUNT_ALIASES.get(row.get("account_name"), row.get("account_name"))
            day = iso_day(row.get("as_of_date"))
            amount = self.amount(row, "closing_balance", f"balance:{row.get('id')}")
            candidate = {"id": f"account:{account}", "as_of": day, "balance_cents": amount,
                "available_cents": None, "kind": "investment" if "余利宝" in str(account) else
                    "restricted" if any(w in str(account) for w in ("保证金", "推广", "聚合")) else "cash",
                "source_id": f"account_balances:{row.get('id')}",
                "period": f"{row.get('period_year')}-{int(row.get('period_month') or 0):02d}"}
            if posted_scope(row):
                if not day or day > self.as_of:
                    continue
                if day not in posted:
                    self.gap("promotion_balance_unproven", "推广子账户不能代表万相台总余额，缺完整账单",
                             key=candidate["source_id"], blocking=True, action="核同日万相台记账记录及前序余额")
                    continue
                endpoint = posted[day]["end"]
                amount = endpoint["balance"]
                candidate.update(balance_cents=amount, source_id=f"promotion_flows:{endpoint['id']}",
                                 name=f"万相台记账余额 {endpoint['ts']} 原件#{endpoint['archive']}")
            self.n["balance_sources"].append({**candidate, "id": candidate["source_id"],
                                                "account_id": candidate["id"]})
            if day and day <= self.as_of and amount is not None:
                balances[account].append(candidate)
            elif not day:
                self.gap("balance_cutoff_unknown", "余额未记录实际截止日期，不冒充今日余额",
                         key=candidate["source_id"], reserve=None)
        for account, rows in balances.items():
            latest = max(rows, key=lambda x: (x["as_of"], x["source_id"]))
            self.n["accounts"].append(latest)
            if latest["as_of"] < self.as_of:
                self.gap("stale_account_balance", f"账户余额截止{latest['as_of']}，需补至共同截止日",
                         key=latest["id"])
        # Preserve undated originals as historical assets instead of silently
        # dropping the bank. They remain unavailable for an exact cash total.
        undated = defaultdict(list)
        for row in self.n['balance_sources']:
            if not row['as_of'] and row['account_id'].removeprefix('account:') not in balances:
                undated[row['account_id']].append(row)
        for identity, rows in undated.items():
            latest = max(rows, key=lambda r:(r['period'], int(r['source_id'].split(':')[-1])))
            self.n['accounts'].append({**latest,'id':identity,'available_cents':None})
        # A deposit is a restricted asset, never a fee or spendable balance.
        # Record timestamps do not establish an actual balance cutoff date.
        for row in self.tables.get('shop_deposits', []):
            identity = f"deposit:{row.get('id')}"
            amount = self.amount(row, 'amount', identity)
            self.n['accounts'].append({'id':identity,'name':f"{row.get('platform') or ''} {row.get('shop_name') or ''}保证金",
                'kind':'restricted','as_of':None,'balance_cents':amount,'available_cents':None,
                'source_id':f"shop_deposits:{row.get('id')}", 'shop_name':row.get('shop_name')})
        seen = set()
        mirrors, paired_ids = self.transfer_mirrors()
        mirrors.update(self.statement_mirrors)
        for row in self.tables.get("alipay_flows", []):
            if row.get("id") in mirrors:
                self.n["manual_decisions"].append({"decision":"original_statement_refund_mirror" if row["id"] in self.statement_mirrors else "same_transfer_two_exports",
                    "excluded_source_id":f"alipay_flows:{row['id']}",
                    "retained_source_id":f"alipay_flows:{mirrors[row['id']]}", "legacy_write":False})
                continue
            day = iso_day(self.cash_timestamp(row))
            if not day or day > self.as_of:
                continue
            amount = self.amount(row, "amount", f"flow:{row.get('id')}")
            if amount is None:
                continue
            correction = self.cash_direction_overrides.get(str(row.get('id')))
            if correction:
                amount = correction['amount_cents']
            account = ACCOUNT_ALIASES.get(row.get("account"), row.get("account"))
            identity = (account, row.get("transaction_no"), row.get("transaction_type"),
                        amount, self.amount(row, "balance", f"flow:{row.get('id')}"),
                        self.cash_timestamp(row) if row.get("balance") is None else None)
            if identity in seen:
                self.gap("duplicate_cash_source", "同源账户流水重复，规范化仅保留一次", key=str(row.get("id")))
                continue
            seen.add(identity)
            recon = str(row.get("reconciliation_type") or "")
            if correction:
                recon = correction['source_category']
            kind = "internal_transfer" if (row.get("id") in paired_ids or rule_for(recon)['route'] == 'transfer') else "unclassified"
            event = {"id": f"alipay:{row.get('id')}",
                "name": str(row.get('remark') or row.get('counterparty') or row.get('transaction_type') or f"流水{row.get('id')}"),
                "transaction_no": row.get('transaction_no'),
                "account_id": f"account:{account}", "date": day,
                "amount_cents": amount, "kind": kind, "source_category": recon or None,
                "source_id": f"alipay_flows:{row.get('id')}", "related_order_id": row.get("related_order_no")}
            destination = row.get("possible_transfer")
            if destination and kind == "unclassified" and not recon and amount < 0:
                event["possible_transfer"] = copy.deepcopy(destination)
            if row.get("id") in self.statement_dates:
                event["date_basis"] = copy.deepcopy(self.statement_dates[row["id"]])
            if row.get("id") in self.cash_date_overrides:
                event["date_basis"] = copy.deepcopy(self.cash_date_overrides[row["id"]])
            if correction:
                event['direction_basis'] = copy.deepcopy(correction)
                self.n['manual_decisions'].append({'cash_event_id': event['id'],
                    'decision': correction['reason'], **copy.deepcopy(correction)})
            self.n["cash_events"].append(event)
            self.cash_by_id[event["id"]] = event
            linked_order = str(row.get("platform_order_no") or "")
            if ((recon == "customer_payment" and amount > 0) or recon == "refund") and re.fullmatch(r"\d{12,30}", linked_order) and linked_order not in self.orders:
                prior = parameters.prior_split_receipt(self.master, row, event, self.history_start_year)
                if prior:
                    self.n["manual_decisions"].append({
                        "decision": "historical_split_receipt", "cash_event_id": event["id"],
                        "order_id": linked_order, "order_day": prior["order_day"],
                        "proof": cost_policy.digest(prior), "legacy_write": False})
                    self.gap("historical_split_settlement_review",
                             f"原订单日期 {prior['order_day']} 早于建账期，分账保留在到账日，差额待核",
                             key=event["id"], month=day[:7], blocking=True,
                             action="核对原订单应收、已收、退款和平台费，不在到账月重复计销售")
                else:
                    self.gap("unmatched_cash_order", "有真实客户收退款流水，但对应订单未在订单来源中；保留现金，不把净到账编造成毛收入",
                        key=event["id"], month=day[:7], blocking=True,
                        action="补该流水对应的原始订单和结算明细，现金只保留同一份")
            if row.get("transaction_no"):
                self.flows_by_no[str(row["transaction_no"])].append(event)
            remark = str(row.get("remark") or "")
            if amount < 0 and "商家权益红包" in remark and "预算追加" in remark:
                self.n["budgets"].append({"id": f"voucher-budget:{row.get('id')}",
                    "month": day[:7], "order_id": None, "category": voucher_budget_label(remark),
                    "fund_cash_event_ids": [event["id"]], "refund_cash_event_ids": [], "uses": [],
                    "source_basis": {"source_id": event["source_id"], "kind": "merchant_voucher_budget"}})
                self.budget_cash_ids.add(event["id"])
                self.claimed_expense_flows.add(event["id"])
                self.gap("voucher_use_unverified", "红包预算已真实扣款，发放/退回明细未齐，保留预算资产和同额管理预留",
                         key=event["id"], reserve=-amount,
                         component=f"budget:voucher-budget:{row.get('id')}:reserve",
                         action="补平台发放及退回明细；按同一预算释放预留，不再次扣现金")
        # A transfer is paired only by an exact shared transaction identity,
        # different owned accounts and opposite amounts. Date proximity alone
        # never proves the two movements are the same transfer.
        for number, events in self.flows_by_no.items():
            allowed = {None} | {code for code, rule in RULES.items() if rule['route'] == 'transfer'}
            for event in events:
                if event["kind"] != "internal_transfer" or event.get("transfer_id"):
                    continue
                candidates = [e for e in events if e["id"] != event["id"]
                    and e["source_category"] in allowed and not e.get("transfer_id")
                    and e["account_id"] != event["account_id"] and e["amount_cents"] == -event["amount_cents"]]
                if len(candidates) != 1:
                    continue
                other = candidates[0]
                reverse = [e for e in events if e["id"] != other["id"] and e["source_category"] in allowed
                    and not e.get("transfer_id") and e["account_id"] != other["account_id"]
                    and e["amount_cents"] == -other["amount_cents"]]
                if len(reverse) == 1:
                    identity = "transfer:" + _digest([number, sorted([event["id"], other["id"]])])[:20]
                    for paired in (event, other):
                        paired["kind"] = "internal_transfer"
                        paired["transfer_id"] = identity
                        paired["pairing_basis"] = "exact_transaction_opposite_amount_distinct_owned_accounts"

        for event in self.n["cash_events"]:
            peer_id = (event.get("direction_basis") or {}).get("peer_id")
            if not peer_id:
                continue
            peer=self.cash_by_id.get(f"alipay:{peer_id}")
            basis = event["direction_basis"]
            if basis.get("basis") == "statement_transfer_credit":
                event["original_related_order_id"] = event["related_order_id"]
                event["related_order_id"] = basis["verified_reference"]
            if (not peer or peer.get("transfer_id") or event.get("transfer_id")
                    or peer["amount_cents"]!=-event["amount_cents"] or peer["account_id"]==event["account_id"]
                    or event.get("related_order_id")!=peer.get("transaction_no")):
                raise ValueError("migration_transfer_conflict")
            for side in (event,peer):
                side["transfer_id"]="transfer:"+_digest([event["id"],peer["id"]])[:20]
                side["kind"]="internal_transfer"
                side["pairing_basis"] = ("original_cell_exact_peer_reference"
                        if basis.get("basis") == "statement_transfer_credit" else "balance_credit_exact_peer_reference")

    def exact_payment(self, number, amount, *, account=None):
        if not number or amount is None or amount <= 0:
            return None
        candidates = [e for e in self.flows_by_no.get(str(number), [])
            if e["amount_cents"] == -amount and e["kind"] != "internal_transfer"
            and e["id"] not in self.budget_cash_ids
            and (not account or e["account_id"] == f"account:{ACCOUNT_ALIASES.get(account, account)}")]
        return candidates[0] if len(candidates) == 1 else None

    def allocate_payment(self, event, component_id, amount, key):
        if not event or amount <= 0:
            return
        # A later, explicit allocation supersedes the same cash's generic
        # reserve. Preserve any unallocated remainder of a split payment.
        left = amount
        for existing in list(self.n["components"]):
            if (existing["id"] == component_id or not existing["source_basis"].get("management_reserve")
                    or existing["source_basis"].get("payment_cash_id") != event["id"] or left <= 0):
                continue
            previous = existing["estimate_cents"] or 0
            moved = min(previous, left)
            left -= moved
            remain = previous - moved
            existing["estimate_cents"] = existing["conservative_cents"] = remain
            for allocation in self.n["allocations"]:
                if allocation["component_id"] == existing["id"]:
                    allocation["amount_cents"] = max(0, allocation["amount_cents"] - moved)
            self.n["allocations"] = [a for a in self.n["allocations"] if a["amount_cents"] > 0]
            for gap in self.n["gaps"]:
                if gap.get("component_id") == existing["id"]:
                    gap["reserve_cents"] = remain
            if remain == 0:
                self.n["components"].remove(existing)
                self.components_by_id.pop(existing["id"], None)
                self.n["gaps"] = [g for g in self.n["gaps"] if g.get("component_id") != existing["id"]]
        payment_id = f"payment:{event['id']}"
        if payment_id not in self.payment_ids:
            self.n["payments"].append({"id": payment_id, "cash_event_id": event["id"],
                                       "refund_cash_event_ids": []})
            self.payment_ids.add(payment_id)
        self.n["allocations"].append({"id": f"allocation:{key}", "payment_id": payment_id,
            "component_id": component_id, "amount_cents": amount})

    def period_reserve(self, key, month, category, amount, source, event=None):
        if event and event["id"] in self.claimed_expense_flows:
            self.n["period_expense_candidates"].append({"id": key, "month": month,
                "category": category, "amount_cents": amount, "source_id": source,
                "deduplication_confirmed": True, "treatment": "same_cash_source_already_included"})
            return
        self.component(None, month, category, amount, reserve=amount, key=key,
            source_basis={"source_id": source, "management_reserve": True,
                          "payment_cash_id": event["id"] if event else None})
        if event:
            self.claimed_expense_flows.add(event["id"])
            self.allocate_payment(event, key, amount, key)

    def _record_beech_freight_split(self, event, total_cents: int, suffix: str) -> None:
        from app.services.unified_finance_order_rules import half_up_cents
        pct = int(self.rule_params["榉木运费我方比例百分数"])
        our_share = half_up_cents(total_cents * pct, 100)
        fac_share = total_cents - our_share
        self._beech_stats["count"] += 1
        self._beech_stats["total_cents"] += total_cents
        self._beech_stats["our_cents"] += our_share
        self._beech_stats["factory_cents"] += fac_share
        if our_share > 0:
            b_key = f"beech-freight:{suffix}"
            self.component(
                None,
                event["date"][:7],
                "木作",
                our_share,
                actual=our_share,
                key=b_key,
                evidence={
                    "source_id": event["source_id"],
                    "rule": "beech_wood_freight_split_v1",
                    "our_pct": pct,
                    "total_freight_cents": total_cents,
                },
                source_basis={
                    "source_id": event["source_id"],
                    "rule": "beech_wood_freight_split_v1",
                    "our_pct": pct,
                    "total_freight_cents": total_cents,
                },
            )
            self.allocate_payment(event, b_key, our_share, b_key)
        if fac_share > 0:
            self.overlap_candidate(
                f"beech-freight-factory:{suffix}",
                event["date"][:7],
                "木作",
                fac_share,
                event["source_id"],
                event,
            )
        else:
            self.claimed_expense_flows.add(event["id"])

    def overlap_candidate(self, key, month, category, amount, source, event=None):
        """Known payment of an already estimated cost is not a second expense.

        Explicit fixed-payroll/rent settlements cannot create a second expense.
        Unallocated payments stay in a separate clearing table. They are not
        proof of an extra expense and cannot replace an arbitrary order cost.
        Original order estimates remain; exposure is reported separately.
        """
        self.n["period_expense_candidates"].append({"id": key, "month": month,
            "category": category, "amount_cents": amount, "source_id": source,
            "cash_event_id": event["id"] if event else None,
            "deduplication_confirmed": False, "treatment": "existing_cost_reserve_pending_allocation"})
        if event:
            self.claimed_expense_flows.add(event["id"])
        self.gap("expense_allocation_required", "付款或账单待对应已有费用；原预估保留，本项不重复增加利润成本",
                 key=event['id'] if event else key, reserve=None, month=month, blocking=True,
                 action="在待核销款项表关联原订单或费用；确属额外费用时按凭据新增，不能按同类总额猜配")

    def normalize_purchases(self):
        from app.services.unified_finance_purchase_evidence import purchase_mirrors
        mirrors = purchase_mirrors(self.tables, self.as_of)
        groups = defaultdict(list)
        for row in self.tables.get("part_purchases", []):
            summary = mirrors.get(str(row.get("id")))
            if summary:
                self.n["manual_decisions"].append({**summary, "source_id": f"part_purchases:{row['id']}",
                    "decision": "重复付款汇总保留原件，按同一笔付款的纸单明细统计；未分配部分仍待核"})
                continue
            purchase_day = iso_day(row.get("purchase_date"))
            if purchase_day and purchase_day > self.as_of:
                continue
            group = f"purchase-file:{row['source_file_id']}" if row.get("source_file_id") else f"purchase:{row.get('id')}"
            groups[group].append(row)
        for hid, rows in groups.items():
            lines = []
            header_values = []
            for row in rows:
                pid = str(row.get("id"))
                amount = self.amount(row, "amount", f"purchase:{pid}")
                total = self.amount(row, "total_amount", f"purchase:{pid}")
                if total is not None:
                    header_values.append(total)
                lines.append({"id": f"purchase-line:{pid}", "header_id": hid,
                    "purchase_no": row.get("purchase_no"), "amount_cents": amount,
                    "order_id": row.get("related_order_no"), "material_code": row.get("material_code"),
                    "quantity": row.get("qty"), "date": iso_day(row.get("purchase_date")),
                    "payment_status_claim": row.get("payment_status"),
                    "payment_confirmed": False, "source_id": f"part_purchases:{pid}"})
            known = sum(x["amount_cents"] for x in lines if x["amount_cents"] is not None)
            complete = all(x["amount_cents"] is not None for x in lines)
            # OCR repeats the one invoice total on every line. A repaired source
            # may instead contain true per-line totals; preserve that distinction.
            unique = set(header_values)
            if len(rows) == 1:
                header_total = header_values[0] if header_values else lines[0]["amount_cents"]
                basis = "single_purchase"
            elif len(unique) == 1:
                header_total = next(iter(unique))
                basis = "repeated_invoice_total_once"
            elif len(header_values) == len(lines) and all(
                    x["amount_cents"] == amount for x, amount in zip(lines, header_values)):
                header_total = known
                basis = "line_totals"
            else:
                header_total = None
                basis = "inconsistent_header_totals"
            header = {"id": hid, "amount_cents": header_total, "known_line_sum_cents": known,
                "line_amounts_complete": complete, "line_count": len(lines), "amount_basis": basis,
                "date": min((x["date"] for x in lines if x["date"]), default=None),
                "source_ids": [x["source_id"] for x in lines]}
            self.n["purchase_headers"].append(header)
            self.n["purchase_lines"].extend(lines)
            if not complete or header_total is None or known != header_total:
                self.gap("purchase_head_line_gap", "采购单头与明细缺额/不一致，禁止累加重复单头总额",
                         key=hid, reserve=header_total if header_total is not None else known)
            if any(r.get("payment_status") not in {"paid", "已付款", "已付"} for r in rows):
                self.n["payables"].append({"id": f"payable:{hid}", "source_header_id": hid,
                    "bill_cents": header_total, "paid_cents": None, "remaining_cents": None,
                    "known_line_sum_cents": known, "status": "payment_allocation_unverified",
                    "date": header["date"], "is_profit_expense": False})
                self.gap("purchase_payment_unallocated", "采购付款状态未形成逐项核销余额，不能推断已付或仍欠总额",
                         key=hid, reserve=None)

    def record_settlement_clearing(self, clearing):
        for event_id, evidence in clearing.items():
            event = self.cash_by_id[event_id]
            if event_id in self.claimed_expense_flows:
                continue
            covered = sum(r["amount_cents"] for r in evidence)
            self.n["period_expense_candidates"].append({
                "id": f"settlement-clearing:{event_id}", "month": event["date"][:7],
                "category": "已有费用付款核销", "amount_cents": covered,
                "cash_event_id": event_id, "source_id": event["source_id"],
                "deduplication_confirmed": True, "order_allocation_confirmed": False,
                "treatment": "existing_accrual_settlement_not_new_expense", "evidence": evidence})
            if covered == -event["amount_cents"]:
                self.claimed_expense_flows.add(event_id)
            else:
                # Preserve the unknown remainder once. The entire transfer is
                # still present in cash; do not pretend its batch is fully paid.
                self.overlap_candidate(f"settlement-remainder:{event_id}", event["date"][:7],
                    "待核归属预留", -event["amount_cents"] - covered, event["source_id"], event)
                self.claimed_expense_flows.add(event_id)
            self.gap("settlement_order_allocation_pending",
                "付款已对应已有费用，不重复扣费用；逐单付款及抵扣分配待核",
                key=event_id, blocking=False,
                action="沿用原账单与付款编号核销；不得另加付款月份费用")


    def normalize_period_expenses(self):
        # Promotion consumption is not the top-up that funded the platform.
        from app.services.promotion_statement import card_returns
        card_credits, pending = card_returns(self.tables.get("promotion_flows", []), self.as_of)
        for r in self.tables.get("promotion_flows", []):
            if r.get("id") in pending and self.month(r.get("transaction_date")):
                self.gap("promotion_return_unverified", "推广退余额缺唯一同单付款证据，保留原费用",
                         key=f"promotion:{r['id']}", action="核原金卡订单和付款退回流水，不抵充值")
        for row in self.tables.get("promotion_flows", []):
            month = self.month(row.get("transaction_date"))
            if not month or row.get("flow_type") != "支出":
                continue
            amount = self.amount(row, "amount", f"promotion:{row.get('id')}")
            if amount is not None:
                credit = card_credits.get(row.get("id"))
                if credit:
                    net = credit["gross_cents"] - credit["returned_cents"]
                    self.component(None, month, "营销推广", net, key=f"promotion:{row['id']}", actual=net,
                        evidence={"source_id": f"promotion_flows:{row['id']}",
                                  "refund_source_id": f"promotion_flows:{credit['refund_id']}"},
                        source_basis={"source": "promotion_flows", "kind": "card_net",
                                      "card_refund": credit,
                                      "review": {"target_cents": credit["gross_cents"],
                                                 "included_cents": credit["returned_cents"],
                                                 "original_estimate_cents": credit["gross_cents"]}})
                    continue
                self.component(None, month, "营销推广", abs(amount),
                    key=f"promotion:{row.get('id')}", actual=abs(amount),
                    evidence={"source_id": f"promotion_flows:{row.get('id')}"},
                    source_basis={"source": "promotion_flows", "kind": "consumption"})
                event = self.exact_payment(row.get("alipay_flow_no"), abs(amount))
                if event:
                    self.claimed_expense_flows.add(event["id"])
                    self.allocate_payment(event, f"promotion:{row.get('id')}", abs(amount), f"promotion:{row.get('id')}")
        # Source records with a cash identity are counted once. Existing salary,
        # rent, tax and order services remain the same obligation when paid.
        for table, field, amount_field in (("daily_operations", "record_date", "amount"),
                ("outsourcing_expenses", "payment_date", "amount"),
                ("brand_marketing", "payment_date", "actual_spend")):
            for row in self.tables.get(table, []):
                month = self.month(row.get(field))
                key = f"{table}:{row.get('id')}"
                amount = self.amount(row, amount_field, key)
                if not month or amount is None or amount <= 0:
                    continue
                category = row.get("category") or row.get("cost_category") or row.get("expense_type") or row.get("project_type")
                event = self.exact_payment(row.get("alipay_flow_no"), amount, account=row.get("payment_account"))
                if event and event["id"] in self.claimed_expense_flows:
                    continue
                if table == "outsourcing_expenses" and category == "固定成本":
                    staff = [s for s in self.tables.get("staff_salaries", []) if s.get("name") == row.get("payee")
                        and self.amount(s, "monthly_cost", f"salary:{s.get('id')}") == amount
                        and iso_day(s.get("active_from")) and iso_day(s["active_from"])[:7] <= month
                        and (not iso_day(s.get("active_to")) or iso_day(s["active_to"])[:7] >= month)]
                    if len(staff) == 1 and event:
                        if event.get("source_category")=="customer_payment" and event["date"][:7]!=month:
                            event["manual_salary_reference"]=key
                            self.gap("manual_salary_reference_review","工资已手工确认，跨月关联的客户款标签流水仍需查证",
                                key=event["id"],month=month,blocking=True,
                                action="工资原已付保留。关联流水与工资性质不符，核对原始付款单，不能重复计费")
                        self.allocate_payment(event, f"fixed:salary:{staff[0]['id']}:{month}", amount, key)
                        self.claimed_expense_flows.add(event["id"])
                    else:
                        self.overlap_candidate(key, month, "人工费用", amount, key, event)
                elif (
                    table == "daily_operations"
                    and event is not None
                    and __import__("app.services.unified_finance_order_rules", fromlist=["is_beech_wood_freight_flow"]).is_beech_wood_freight_flow(
                        {"counterparty": row.get("recipient"), "remark": f"{row.get('item') or ''} {row.get('remark') or ''}"}
                    )
                ):
                    self._record_beech_freight_split(event, amount, str(event["id"]).removeprefix("alipay:"))
                elif any(word in str(category) for word in ("物流", "安装", "税费", "房租", "工资")):
                    self.overlap_candidate(key, month, category, amount, key, event)
                else:
                    from app.services.unified_finance_classification import infer_daily_operation_overlap
                    inferred_overlap = infer_daily_operation_overlap(row) if table == "daily_operations" else None
                    if inferred_overlap:
                        self.overlap_candidate(key, month, inferred_overlap, amount, key, event)
                    else:
                        output_category = "品牌支出" if table == "brand_marketing" else (
                            "人工费用" if table == "outsourcing_expenses" else
                            category if category in {"AI与软件", "营销推广", "样品开发"} else "待核杂费")
                        self.period_reserve(key, month, output_category, amount, key, event)
                        if output_category == "待核杂费":
                            self.gap("expense_category_unverified", "有真实支出金额，先计管理预留；购买内容与订单归属待核",
                                key=key, reserve=amount, component=key)
        for row in self.tables.get("after_sales", []):
            oid = str(row.get("platform_order_no") or "")
            order = self.active_orders.get(oid)
            prefixed_payment = None
            if not order and re.fullmatch(r'T200P\d{12,30}', oid):
                # The original Alipay router kept its order prefix. Recover
                # only this exact identity, with one explicit real payment and
                # no saved refund or competing payment link. Never name-match.
                candidate = self.active_orders.get(oid[5:])
                values = [(field, self.amount(row, field, f"aftersales:{row.get('id')}"))
                    for field in ('direct_compensation', 'second_visit_fee', 'return_pack_freight', 'refill_freight', 'good_review_refund')]
                positive = [(field, value) for field, value in values if value is not None and value > 0]
                if (candidate and self.amount(candidate, 'refund_amount', oid) == 0 and len(positive) == 1
                        and positive[0][0] != 'good_review_refund'
                        and not any(link.get('after_sales_id') == row.get('id')
                            for link in self.tables.get('after_sales_payment_links', []))):
                    prefixed_payment = self.exact_payment(row.get('alipay_flow_no'), positive[0][1])
                    if (prefixed_payment and prefixed_payment.get('source_category') == 'aftersales'
                            and prefixed_payment['id'] not in self.claimed_expense_flows):
                        oid, order = oid[5:], candidate
                    else:
                        prefixed_payment = None
            if not order:
                continue
            # Skip automatic guarantee-refund mirror rows already reclassified into order refunds
            is_reclassified_margin_refund = row.get("id") in self.margin_mirror_ids
            # In-platform compensation can already be the order refund. Only
            # separately identified service/direct-payment fields are candidates.
            fields = ["direct_compensation", "second_visit_fee", "return_pack_freight", "refill_freight"]
            if row.get("payment_link_managed"):
                fields.append("good_review_refund")
            for field in fields:
                if field == "direct_compensation" and is_reclassified_margin_refund:
                    continue
                amount = self.amount(row, field, f"aftersales:{row.get('id')}")
                if amount is not None and amount > 0:
                    key = f"aftersales:{row.get('id')}:{field}"
                    self.component(oid, self.month(order["order_date"]), "aftersales", amount,
                        key=key,
                        **({'actual': amount, 'evidence': {'source_id': f"after_sales:{row.get('id')}",
                            'cash_event_id': prefixed_payment['id'], 'basis': 'exact_T200P_order_and_single_payment'}}
                            if prefixed_payment else {}),
                        source_basis={"source": "after_sales", "field": field, "refund_excluded": True})
                    if prefixed_payment:
                        self.allocate_payment(prefixed_payment, key, amount, key)
                        self.claimed_expense_flows.add(prefixed_payment['id'])

    def inactive_return_freight(self):
        """A cancelled order has no sales row. A proved reverse freight bill survives."""
        rows = self.tables.get("after_sales", [])
        references = Counter(str(r.get("alipay_flow_no")) for r in rows if r.get("alipay_flow_no"))
        links = self.tables.get("after_sales_payment_links", [])
        for row in rows:
            oid = str(row.get("platform_order_no") or "")
            order = self.orders.get(oid)
            if (not order or oid in self.active_orders or order.get("is_refill")
                    or order.get("status") not in ("cancelled", "closed")
                    or not self.month(order.get("order_date")) or row.get("id") is None):
                continue
            cid = f"aftersales:{row['id']}:return_pack_freight"
            amount = self.amount(row, "return_pack_freight", cid)
            if not amount or amount < 0:
                continue
            month = self.month(order["order_date"])
            tx = str(row.get("alipay_flow_no") or "")
            event = self.exact_payment(tx, amount)
            linked = [r for r in links if r.get("after_sales_id") == row["id"]
                      or (event and f"alipay:{r.get('alipay_flow_id')}" == event["id"])]
            # An unassigned suggestion for this same return is not another payment.
            suggestion = (len(linked) == 1 and linked[0].get("status") == "proposed"
                          and linked[0].get("accounting_target") == "aftersales"
                          and linked[0].get("category") == "return_service"
                          and linked[0].get("order_id") is None and linked[0].get("after_sales_id") is None
                          and self.amount(linked[0], "allocated_amount", cid) == amount)
            if (not event or references[tx] != 1 or row.get("second_inbound_confirmed") != "已确认"
                    or event.get("source_category") != "aftersales" or row.get("payment_link_managed")
                    or event["id"] in self.claimed_expense_flows or f"payment:{event['id']}" in self.payment_ids
                    or (linked and not suggestion)
                    or any(self.amount(order, field, oid) == amount for field in
                           ("actual_freight", "actual_logistics", "actual_install", "actual_packing"))):
                self.gap("inactive_return_freight_pending", "取消订单有返程费用，付款或覆盖范围待核",
                         key=cid, reserve=amount, month=month, blocking=True,
                         action="按流水号核对返程支出与原订单费用，避免重复")
                continue
            self.component(None, month, "售后", amount, actual=amount, key=cid,
                           evidence={"source_id": f"after_sales:{row['id']}", "cash_event_id": event["id"]},
                           source_basis={"original_order_id": oid, "source_id": f"after_sales:{row['id']}",
                                         "payment_cash_id": event["id"], "field": "return_pack_freight"})
            self.allocate_payment(event, cid, amount, cid)
            self.claimed_expense_flows.add(event["id"])

    def clear_sales_tax(self):
        # Historical expense tax is built after regular cash classification.
        # Wait for both sets of provisions before matching the original payment.
        from app.services.unified_finance_settlement_evidence import tax_cash_evidence
        events = [event for event, _ in self.tax_candidates]
        self.record_settlement_clearing(tax_cash_evidence(
            self.tables, events, self.n["components"], self.source.get("verified_tax_evidence"),
            self.claimed_expense_flows))
        for event, category in self.tax_candidates:
            if event["id"] not in self.claimed_expense_flows:
                self.overlap_candidate("cash-cost:" + event["id"].split(":")[-1], event["date"][:7],
                    category, -event["amount_cents"], event["source_id"], event)

    def normalize_flow_expenses(self):
        self.tax_candidates = []
        # Explicit flow classifications are projected into their existing ERP
        # categories. Pending personal-card purchases remain a named reserve.
        from app.services.unified_finance_settlement_evidence import refund_covered_aftersales, fully_refunded_pending_purchases
        refund_covered = refund_covered_aftersales(self.tables, self.n['cash_events'])
        for oid, proof in getattr(self, "child_returns", {}).items():
            if self.effective_refund_by_oid.get(oid) == proof["amount_cents"]:
                refund_covered.update(f"alipay:{i}" for i in proof["flow_ids"])
        returned_purchases = fully_refunded_pending_purchases(self.tables, self.n['cash_events'])
        used_cash = {key for payment in self.n['payments'] for key in
            [payment.get('cash_event_id'), *payment.get('refund_cash_event_ids', [])]}
        from app.services.unified_finance_classification import rule_for, infer_remarked_flow_rule, slab_payment_routes, delivery_review_ids
        delivery_ids = delivery_review_ids(self.tables, self.cash_by_id, self.master) - used_cash
        slab_routes = slab_payment_routes(self.tables, self.cash_by_id, self.master)
        from app.services.unified_finance_order_rules import is_beech_wood_freight_flow
        beech_pct = int(self.rule_params["榉木运费我方比例百分数"])
        for row in self.tables.get("alipay_flows", []):
            event = self.cash_by_id.get(f"alipay:{row.get('id')}")
            if not event or event["amount_cents"] >= 0:
                continue
            proof = returned_purchases.get(event["id"])
            mirror = (proof or {}).get("automatic_spend_mirror")
            claimed = event["id"] in self.claimed_expense_flows
            if claimed and not mirror:
                continue
            if mirror:
                # Only retire an exact, unallocated daily mirror, never another
                # payment, inventory allocation, fixed expense or order estimate.
                daily = mirror.startswith("daily_operations:")
                candidates = [r for r in self.n["period_expense_candidates"] if r.get("cash_event_id") == event["id"]]
                gap_id = "expense_allocation_required:" + event["id"]
                if (claimed != daily or len(candidates) != int(daily)
                        or (daily and (candidates[0]["id"] != mirror or candidates[0].get("deduplication_confirmed")
                            or candidates[0].get("treatment") != "existing_cost_reserve_pending_allocation"
                            or candidates[0].get("amount_cents") != -event["amount_cents"]
                            or sum(g["id"] == gap_id for g in self.n["gaps"]) != 1))
                        or any(ref in self.budget_cash_ids or ref in refund_covered
                               for ref in [event["id"], *proof["refund_cash_event_ids"]])):
                    continue
            recon = event.get('source_category')
            rule = rule_for(recon)
            if event["id"] in delivery_ids and event["id"] not in self.budget_cash_ids:
                rule = rule_for("logistics")
            if recon in {"pending_review", "other"}:
                inferred = infer_remarked_flow_rule(row) or slab_routes.get(event["id"])
                if inferred is not None:
                    rule = inferred
                    if inferred['route'] == 'evidence':
                        event['source_category'] = inferred['code']
                        continue
            if (proof and (mirror or rule['route'] in ('period', 'balance'))
                    and event['id'] not in refund_covered
                    and not used_cash.intersection([event['id'], *proof['refund_cash_event_ids']])
                    and not self.claimed_expense_flows.intersection(proof['refund_cash_event_ids'])):
                if mirror and claimed:
                    self.n["period_expense_candidates"].remove(candidates[0])
                    self.n["gaps"] = [g for g in self.n["gaps"] if g["id"] != gap_id]
                # A personal purchase stays outside P&L. Only an existing
                # provisional expense has a cost component to reverse.
                if rule['route'] == 'period':
                    self.component(None,event['date'][:7],rule['category'],-event['amount_cents'],
                        reserve=-event['amount_cents'],actual=0,evidence=proof,
                        key=f"cash-expense:{row.get('id')}",
                        source_basis={'source_id':event['source_id'],'management_reserve':True,
                            'payment_cash_id':event['id'],'full_refund':proof})
                payment_id=f"payment:{event['id']}"
                self.n['payments'].append({'id':payment_id,'cash_event_id':event['id'],
                    'refund_cash_event_ids':proof['refund_cash_event_ids'], 'full_refund':proof})
                self.payment_ids.add(payment_id)
                self.n['period_expense_candidates'].append({'id':f'full-refund:{event["id"]}',
                    'month':event['date'][:7],'category':'原支出已全额退回',
                    'amount_cents':-event['amount_cents'],'cash_event_id':event['id'],
                    'source_id':event['source_id'],'deduplication_confirmed':True,
                    'treatment':('原付款已全额退回，自动生成的对应记录不再待分配' if mirror else
                        '原付款已全额退回，冲回同笔待核预留；不是新增收入'
                        if rule['route']=='period' else '个人往来款已原路全额退回；不计营业收入或费用'),
                    'evidence':proof})
                self.claimed_expense_flows.update([event['id'], *proof['refund_cash_event_ids']])
                used_cash.update([event['id'], *proof['refund_cash_event_ids']])
                if proof.get('legacy_purchase_refund'):
                    resolved={f'unmatched_cash_order:{ref}' for ref in proof['refund_cash_event_ids']}
                    self.n['gaps']=[g for g in self.n['gaps'] if g['id'] not in resolved]
                continue
            if event['id'] in refund_covered:
                self.claimed_expense_flows.add(event['id'])
                self.n['period_expense_candidates'].append({
                    'id': f'refund-clearing:{event["id"]}', 'month': event['date'][:7],
                    'category': '已计订单退款', 'amount_cents': -event['amount_cents'],
                    'cash_event_id': event['id'], 'source_id': event['source_id'],
                    'deduplication_confirmed': True,
                    'treatment': 'exact_platform_refund_cash_equals_saved_order_refund'})
                continue
            if is_beech_wood_freight_flow(row):
                self._record_beech_freight_split(event, -event["amount_cents"], str(row.get("id")))
                continue
            if rule['route'] == 'period':
                key = f"cash-expense:{row.get('id')}"
                self.period_reserve(key, event["date"][:7], rule['category'], -event["amount_cents"], event["source_id"], event)
                if recon in {"pending_review", "other"} and rule['category'] == '待核杂费':
                    self.gap("expense_category_unverified", "付款内容未核清，按实际支出保守计入待核杂费",
                        key=key, reserve=-event["amount_cents"], component=key)
            elif rule['route'] == 'overlap':
                if recon == "tax":
                    self.tax_candidates.append((event, rule['category']))
                    continue
                self.overlap_candidate(f"cash-cost:{row.get('id')}", event["date"][:7], rule['category'],
                    -event["amount_cents"], event["source_id"], event)
        self.n["beech_freight_summary"] = {
            "our_pct": beech_pct,
            "factory_pct": 100 - beech_pct,
            "flow_count": self._beech_stats["count"],
            "total_cents": self._beech_stats["total_cents"],
            "our_cents": self._beech_stats["our_cents"],
            "factory_cents": self._beech_stats["factory_cents"],
        }

    def normalize_payment_evidence(self):
        # A saved explicit final-cost confirmation can be backed by an exact
        # payment even when the carrier did not issue a separate service bill.
        for component in self.n['components']:
            for actual in component.get('actuals', []):
                evidence = actual.get('evidence') or {}
                if evidence.get('source') != 'saved_user_confirmation_and_exact_payment':
                    continue
                event = self.cash_by_id.get(evidence.get('cash_event_id'))
                if event and event['id'] not in self.claimed_expense_flows:
                    self.allocate_payment(event, component['id'], actual['amount_cents'], component['id'])
                    self.claimed_expense_flows.add(event['id'])
        # A recorded settlement is a candidate until it names a real outgoing
        # flow and the exact batch's obligations add to the same amount.
        for payment in self.tables.get("factory_settlement_payments", []):
            if payment.get("reversed_at"):
                continue
            amount = self.amount(payment, "paid_amount", f"factory-payment:{payment.get('id')}")
            event = self.exact_payment(payment.get("alipay_flow_no"), amount)
            rows = [r for values in self.factory.values() for r in values
                    if r.get("settlement_payment_id") == payment.get("id")]
            pieces = [(f"order:{r.get('platform_order_no')}:wood",
                       self.amount(r, "factory_bill_amount", f"factory:{r.get('id')}"), r) for r in rows]
            if (not event or not pieces or any(v is None or k not in self.components_by_id for k, v, _ in pieces)
                    or sum(v for _, v, _ in pieces) != amount):
                self.gap("factory_payment_evidence_incomplete", "工厂销账记录缺真实付款或完整逐单金额，未伪造已付",
                         key=str(payment.get("id")), reserve=amount)
                continue
            for component_id, value, row in pieces:
                self.allocate_payment(event, component_id, value, f"factory:{row.get('id')}:{payment['id']}")
            self.claimed_expense_flows.add(event["id"])

        # A known supplier batch can contain several transfers or non-cash
        # material credits. Failure of the exact *per-order* allocation above
        # must not turn its payment into another P&L expense in the cash month.
        from app.services.unified_finance_settlement_evidence import settlement_cash_evidence
        clearing = settlement_cash_evidence(self.tables, self.n["cash_events"])
        self.record_settlement_clearing(clearing)
        from app.services.unified_finance_settlement_evidence import clear_material_offsets, clear_freight_splits, clear_factory_groups
        clear_material_offsets(self)
        clear_freight_splits(self)
        clear_factory_groups(self)

        order_ids = {o.get("id"): oid for oid, o in self.active_orders.items()}
        fields = {"price_difference": "good_review_refund", "review_refund": "good_review_refund",
                  "customer_compensation": "direct_compensation", "repair_service": "second_visit_fee",
                  "onsite_service": "second_visit_fee", "return_service": "return_pack_freight",
                  "misc_after_sales": "direct_compensation"}
        grouped = defaultdict(list)
        for link in self.tables.get("after_sales_payment_links", []):
            if link.get("status") != "confirmed":
                continue
            oid = order_ids.get(link.get("order_id"))
            event = self.cash_by_id.get(f"alipay:{link.get('alipay_flow_id')}")
            amount = self.amount(link, "allocated_amount", f"aftersales-link:{link.get('id')}")
            if link.get("accounting_target") == "order_install":
                cid = f"order:{oid}:install"
            else:
                cid = f"aftersales:{link.get('after_sales_id')}:{fields.get(link.get('category'))}"
            if (not oid or not event or event["amount_cents"] >= 0 or amount is None or amount <= 0
                    or amount > -event["amount_cents"] or cid not in self.components_by_id):
                self.gap("aftersales_payment_evidence_incomplete", "已确认售后关联缺有效订单/费用组件或真实付款",
                         key=str(link.get("id")), reserve=amount)
                continue
            grouped[cid].append((link, event, amount))
        allocated_events = {}
        for cid, links in grouped.items():
            component = self.components_by_id[cid]
            # These are genuine expense events but not proof every service on
            # the order is complete. Uncovered estimate remains conservative.
            if not component["actuals"]:
                for link, event, amount in links:
                    component["actuals"].append({"id": f"aftersales-link:{link['id']}", "start": 0,
                        "quantity": 1, "amount_cents": amount, "final": False,
                        "evidence": {"source_id": f"after_sales_payment_links:{link['id']}",
                                     "cash_event_id": event["id"], "status": "confirmed"}})
            for link, event, amount in links:
                self.allocate_payment(event, cid, amount, f"aftersales-link:{link['id']}")
                self.claimed_expense_flows.add(event["id"])
                allocated_events[event['id']] = event
        for event_id, event in allocated_events.items():
            allocated = sum(a['amount_cents'] for a in self.n['allocations']
                if a['payment_id'] == f'payment:{event_id}')
            remainder = -event['amount_cents'] - allocated
            if remainder > 0:
                self.overlap_candidate(f'aftersales-remainder:{event_id}', event['date'][:7],
                    '售后', remainder, event['source_id'], event)

    def apply_coupon_history(self, statements):
        # History changes only proved actuals. Never extend a temporary reserve
        # rate outside its own window or infer the pay day from order creation.
        for oid, fact in (self.master or {}).get("coupon_history", {}).items():
            order = self.active_orders.get(oid)
            rows = statements.get(oid, [])
            coupons = [r for r in rows if r.get("coupon")]
            observed = sorted([r["source_id"], iso_day(r["settle_time"]), r["expense"], r["income"]]
                              for r in coupons)
            component = self.components_by_id.get(f"order:{oid}:platform")
            if (not order or order.get("platform") not in ("淘宝", "天猫", "taobao", "tmall")
                    or not component or self.coupon_window(order)
                    or any(a["amount_cents"] != 0 for a in component["actuals"])
                    or any(r["income"] is None or r["expense"] is None for r in rows)
                    or any(r["expense"] and not (r["coupon"] or r["is_fee"] or r["is_refund"]) for r in rows)
                    or any(r["source"] not in ("alipay", "agent", "wechat") for r in rows)
                    or not coupons or observed != sorted(fact["lines"])
                    or len({r["source"] for r in rows}) != 1
                    or not any(r["payment"] and not r["coupon"] for r in rows)
                    or sum(r["expense"] - r["income"] for r in coupons) < 0):
                self.gap("coupon_history_stale", "历史全资券与本次订单、付款或退款不一致，须重核原件",
                         key=oid, month=fact["payment_day"][:7], blocking=True,
                         action="核对付款日、全部结算明细和独立核定费用，保留原口径")
                continue
            for r in coupons:
                r.update(is_fee=True, coupon_fee=True, is_coupon_advance=False,
                         history={k:fact[k] for k in ("payment_day","start","end")})

    def normalize_receivables(self):
        statements = defaultdict(list)
        seen = set()
        from app.services.unified_finance_classification import customer_settlement
        for row in self.tables.get("order_settlements", []):
            oid = str(row.get("order_no") or "")
            day = iso_day(self.settlement_timestamp(row))
            if oid not in self.active_orders or not day or day > self.as_of:
                continue
            key = row.get("pay_no") or f"settlement:{row.get('id')}"
            if key in seen:
                self.gap("duplicate_settlement_source", "同支付身份的结算记录只取一次", key=str(row.get("id")))
                continue
            seen.add(key)
            income = self.amount(row, "income", f"settlement:{row.get('id')}")
            expense = self.amount(row, "expense", f"settlement:{row.get('id')}")
            text = str(row.get("description") or "") + " " + str(row.get("remark") or "")
            # Shop migration/deposit/withdrawal are cash movements, not an
            # order's customer receipts, even if a legacy importer attached it.
            if "店铺过户" in text or row.get("entry_type") in {"转账", "提现", "保证金扣款"}:
                continue
            window=self.coupon_window(self.active_orders[oid])
            words = parameters.bill_rules(self.master)
            coupon=any(term in text for term in words['清算·消费券'])
            coupon_fee=coupon and bool(window and window['mode']=='full' or any(term in text for term in words['清算·商家承担']))
            statements[oid].append({"source_id": f"order_settlements:{row.get('id')}",
                "income": income, "expense": expense, "source": row.get("source"),
                "payment": customer_settlement(row.get("entry_type"), income, row.get("description"), row.get("remark")),
                "is_fee": any(word in text for word in ('软件服务费','支付手续费','技术服务费')) or coupon_fee,
                "coupon":coupon, "coupon_fee":coupon_fee,
                "is_coupon_advance": coupon and not coupon_fee,
                "is_refund": "退款" in str(row.get("entry_type") or "") or "退款" in text,
                "entry_type": row.get("entry_type"), "settle_time": str(self.settlement_timestamp(row)),
                "pay_no": row.get("pay_no")})
        self.apply_coupon_history(statements)
        from app.services.unified_finance_classification import receipt_allowed, receipt_identity
        raw_receipts = {}
        exact = defaultdict(list)
        subowners = defaultdict(set)
        candidates = defaultdict(list)
        for detail in self.tables.get("order_details", []):
            if detail.get("sub_order_no") and detail.get("order_no"):
                subowners[str(detail["sub_order_no"])].add(str(detail["order_no"]))
        for row in self.tables.get("alipay_flows", []):
            event = self.cash_by_id.get(f"alipay:{row.get('id')}")
            raw_receipts[f"alipay:{row.get('id')}"] = row
            oid = str(row.get("platform_order_no") or "")
            if (event and not oid and row.get("transaction_type") == "交易退款"
                    and row.get("reconciliation_type") in {"refund", "refund_out"}
                    and event["amount_cents"] < 0 and event["account_id"] == "account:企业号"
                    and row.get("transaction_no")):
                sub = str(row.get("related_order_no") or "").partition("_")[0]
                refs = set(re.findall(r"T200P([0-9]{15,22})(?![0-9])", str(row.get("remark") or "")))
                if sub and len(refs) == 1 and refs == subowners.get(sub):
                    candidates[next(iter(refs))].append((row, event))
            if not oid and str(row.get("related_order_no") or "").startswith("T200P"):
                oid = str(row.get("related_order_no"))[5:]
            if event and oid in self.active_orders and ACCOUNT_ALIASES.get(row.get("account"), row.get("account")) == "企业号":
                exact[oid].append((row, event))
        flow_ref_owners = defaultdict(list)
        for oid, row in self.active_orders.items():
            if row.get("alipay_flow_no"):
                flow_ref_owners[str(row["alipay_flow_no"])].append(oid)
        for order in self.n["orders"]:
            oid = order["id"]
            rows = statements[oid]
            refund_matching_unknown = False
            if rows:
                # The legacy T200P router omits transaction refunds. Reconcile
                # exact cash refunds against statement refunds one-to-one, then
                # append only proven missing events, preserving signed net cash.
                cash_refunds = [(r, e) for r, e in exact[oid] if r.get("reconciliation_type") == "refund"
                    and r.get("transaction_type") == "交易退款" and e["amount_cents"] < 0]
                # An official guarantee-funded customer refund can be exported
                # as "其它". Require its original T200P identity and refund text,
                # plus agreement of ALL customer refund amounts with the order.
                guarantee_refunds = [(r, e) for r, e in exact[oid]
                    if r.get("transaction_type") == "其它" and r.get("reconciliation_type") in {"refund", "refund_out"}
                    and e["amount_cents"] < 0 and r.get("related_order_no") == "T200P" + oid
                    and "保证金退款-" in str(r.get("remark") or "")
                    and re.search(r"T200P" + re.escape(oid) + r"(?![0-9])", str(r.get("remark") or ""))
                    and not any(word in str(r.get("remark") or "") for word in ("消费券", "划转", "过户", "内部转账"))]
                expected_refund = self.effective_refund_by_oid.get(oid, self.amount(self.active_orders[oid], "refund_amount", oid))
                extras = candidates.get(oid, [])
                if extras:
                    txs = [r["transaction_no"] for r,e in extras]
                    proof = getattr(self, "child_returns", {}).get(oid)
                    split = (proof and sorted(r["id"] for r, _ in extras) == proof["flow_ids"]
                             and not cash_refunds and proof["amount_cents"] == expected_refund)
                    confirmed = (not guarantee_refunds and (split or len(set(txs)) == len(txs))
                        and not set(txs).intersection(r.get("pay_no") for r in rows)
                        and not any(r["is_refund"] and not (r["is_fee"] or r["is_coupon_advance"]) for r in rows)
                        and sum(r["income"] or 0 for r in rows if r["entry_type"] == "交易付款") == order["gross_cents"]
                        and expected_refund == -sum(e["amount_cents"] for _,e in extras + cash_refunds))
                    if confirmed:
                        cash_refunds.extend(extras)
                    else:
                        if not all(any(r.get("pay_no") == tx and r["is_refund"] and not r["is_fee"]
                                       and r["expense"] == -ev["amount_cents"] for r in rows)
                                   for tx,(_,ev) in zip(txs,extras)):
                            total = -sum(ev["amount_cents"] for _,ev in extras)
                            self.gap("suborder_refund_conflict", f"子单已退{total/100:.2f}元，主单或结算记录冲突",
                                     key=oid, month=order["month"], reserve=total, blocking=True,
                                     action="核原单退款及售后记录；现金已出，禁止重复退款")
                if guarantee_refunds and expected_refund == -sum(e["amount_cents"] for _, e in cash_refunds + guarantee_refunds):
                    cash_refunds.extend(guarantee_refunds)
                matched = set()
                for sr in [r for r in rows if r["is_refund"] and not r["is_fee"] and not r["is_coupon_advance"]]:
                    choices = [(r, e) for r, e in cash_refunds if e["id"] not in matched
                        and sr["income"] == 0 and sr["expense"] == -e["amount_cents"]
                        and sr["settle_time"] == str(self.cash_timestamp(r))]
                    if len(choices) == 1:
                        matched.add(choices[0][1]["id"])
                    elif cash_refunds:
                        refund_matching_unknown = True
                if refund_matching_unknown:
                    self.gap("refund_source_overlap_unverified", "结算退款与支付宝退款无法唯一配对，保留两份原件待核，不重复相加",
                             key=oid, month=order["month"])
                else:
                    if len(cash_refunds) == 1 and expected_refund == -cash_refunds[0][1]["amount_cents"]:
                        ev = cash_refunds[0][1]
                        for ref in self.n["refunds"]:
                            if (ref["id"] == f"order:{oid}:refund" and not ref.get("event_date")
                                    and ref["amount_cents"] == expected_refund and ev.get("date")):
                                ref.update(event_date=ev["date"], date_source_id=ev["source_id"])
                    for row, event in cash_refunds:
                        if event["id"] in matched:
                            continue
                        rows.append({"source_id": event["source_id"], "income": 0, "expense": -event["amount_cents"],
                            "source": "exact_alipay_refund_missing_from_statement", "is_fee": False,
                            "is_coupon_advance": False, "is_refund": True, "entry_type": "交易退款"})
            received, fee = None, None
            evidence_ids, allocations = [], []
            observed = None
            if rows and all(r["income"] is not None and r["expense"] is not None for r in rows):
                observed = sum(r["income"] - r["expense"] for r in rows)
                # Fee-only evidence cannot be presented as a complete receipt.
                if any(r.get("payment") and not r["is_fee"] and not r["is_coupon_advance"] for r in rows) and not refund_matching_unknown:
                    received = observed
                unknown = [r for r in rows if r["expense"] > 0 and not (r["is_fee"] or r["is_coupon_advance"] or r["is_refund"])]
                fee_rows = [r for r in rows if r["is_fee"]]
                fee_total = sum(r["expense"] - r["income"] for r in fee_rows)
                if not unknown and fee_total >= 0:
                    fee = fee_total
                evidence_ids = [r["source_id"] for r in rows]
                if fee and f"order:{oid}:platform" in self.components_by_id:
                    cid = f"order:{oid}:platform"
                    component = self.components_by_id[cid]
                    previous = sum(a["amount_cents"] for a in component["actuals"])
                    if not component["actuals"] or previous < fee:
                        if component["actuals"]:
                            self.gap("confirmed_fee_below_statement", "已确认平台费小于真实结算扣费，保留实际扣费并复核确认版本",
                                     key=oid, month=order["month"])
                        component["actuals"] = [{"id": f"settlement-fee:{oid}", "start": 0, "quantity": 1,
                            "amount_cents": fee, "final": False, "evidence": {"source_ids": [r["source_id"] for r in fee_rows],
                                "basis": "explicit_software_service_fee; activity_estimate_not_released"}}]
                    if any(r.get("history") for r in fee_rows):
                        if previous or len(component["actuals"]) != 1 or component["actuals"][0]["id"] != f"settlement-fee:{oid}":
                            raise ValueError("历史全资券存在独立核定费用，禁止覆盖")
                        component["actuals"][0]["evidence"]["basis"] = (
                            "verified_full_coupon_and_statement_fees; activity_estimate_not_released")
                        component["source_basis"]["fee_operands"] = [
                            [r["source_id"], r["expense"] - r["income"]] for r in fee_rows]
                    allocations = [{"id": f"settled-fee:{oid}", "component_id": cid, "amount_cents": fee,
                                    "evidence": {"source_ids": [r["source_id"] for r in fee_rows]}}]
                if unknown:
                    self.gap("settlement_deduction_unclassified", "结算单存在未分清性质的扣款，实际到账保留，费用核销待分类",
                             key=oid, month=order["month"])
            else:
                # Fallback to an explicitly linked payment number only when it
                # belongs to one order, excluding routed T200P mirror records.
                number = str(self.active_orders[oid].get("alipay_flow_no") or "")
                linked = self.flows_by_no.get(number, []) if len(flow_ref_owners[number]) == 1 else []
                positives = [e for e in linked if e["amount_cents"] > 0]
                def compatible(e):
                    raw = raw_receipts.get(e["id"], {})
                    identity = receipt_identity(raw.get("platform_order_no"), raw.get("related_order_no"))
                    return (identity in ("", oid) and e["kind"] != "internal_transfer"
                            and raw.get("reconciliation_status") not in ("ignored", "opening_balance"))
                def valid_receipt(e):
                    raw = raw_receipts.get(e["id"], {})
                    return (compatible(e) and receipt_allowed(e["amount_cents"], e.get("source_category"),
                                                raw.get("transaction_type"), raw.get("remark")))
                if (len(positives) == 1 and valid_receipt(positives[0])
                        and all(compatible(e) and e["account_id"] == positives[0]["account_id"] and
                                (e["amount_cents"] > 0 or e.get("source_category") in ("platform_fee", "refund", "refund_out"))
                                for e in linked)):
                    observed = sum(e["amount_cents"] for e in linked)
                    received = observed
                    evidence_ids = [e["source_id"] for e in linked]
                else:
                    receipts = [e for r, e in exact[oid] if r.get("reconciliation_type") == "customer_payment" and valid_receipt(e)]
                    refunds = [e for r, e in exact[oid] if r.get("reconciliation_type") in {"refund", "refund_out"} and e["amount_cents"] < 0]
                    observed = sum(e["amount_cents"] for e in receipts + refunds) if receipts else None
                    evidence_ids = [e["source_id"] for e in receipts + refunds]
                    received = observed
            # Coupon advances have already reduced net cash. They are neither
            # customer arrears nor an additional platform expense.
            advances = [r for r in rows if r["is_coupon_advance"] and not r["is_fee"]]
            cleared = {}
            coupon_lines = [dict(source_id=r["source_id"], day=iso_day(r["settle_time"]),
                                 debit=r["expense"], credit=r["income"], merchant=r["is_fee"],
                                 **({"history": r["history"]} if r.get("history") else {}))
                            for r in rows if r.get("coupon") and r["expense"] is not None and r["income"] is not None]
            if coupon_lines:
                cleared["coupon_lines"] = coupon_lines
            if advances and received is not None and fee is not None:
                cleared = {**cleared, "coupon_debit_cents": sum(r["expense"] for r in advances),
                    "coupon_credit_cents": sum(r["income"] for r in advances),
                    "coupon_sources": [r["source_id"] for r in advances]}
            self.n["receivables"].append({"id": f"receivable:{oid}", "order_id": oid, **cleared,
                "expected_cents": order["gross_cents"], "received_cents": received,
                "observed_net_receipt_cents": observed, "settlement_fee_cents": fee,
                "settlement_allocations": allocations, "evidence": {"source_ids": evidence_ids,
                    "reason": "exact_order_settlement_net; mirrored_alipay_not_counted_twice" if rows else
                        "exact_cash_identity; fee_classification_requires_statement"}})

    def deduplicate_platform_fee_aftersales(self):
        """Keep an erroneous automatic after-sales mirror visible at zero cost.

        Only a fee already consumed from the exact original settlement qualifies;
        human compensation and unrelated service costs remain unchanged.
        """
        from app.services.unified_finance_classification import exact_settlement_mirrors
        consumed = {}
        for component in self.n['components']:
            if component['category'] != 'platform':
                continue
            for actual in component['actuals']:
                evidence = actual.get('evidence') or {}
                if evidence.get('basis') != 'explicit_software_service_fee; activity_estimate_not_released':
                    continue
                for ref in evidence.get('source_ids', []):
                    consumed[ref] = component['order_id']
        mirrors = exact_settlement_mirrors(self.tables, consumed)
        flows = defaultdict(list)
        for flow in self.tables.get('alipay_flows', []):
            flows[str(flow.get('transaction_no') or '')].append(flow)
        linked = {r.get('after_sales_id') for r in self.tables.get('after_sales_payment_links', [])}
        for row in self.tables.get('after_sales', []):
            if row.get('status') != 'auto' or row.get('payment_link_managed') or row.get('id') in linked:
                continue
            oid = str(row.get('platform_order_no') or '')
            key = f'aftersales:{row.get("id")}:direct_compensation'
            reason = str(row.get('reason') or '')
            amount = self.amount(row, 'direct_compensation', key)
            # Alipay reuses one transaction number for payment, fee and refund.
            # Select the unique consumed fee fact, never the number alone.
            matches = [flow for flow in flows.get(str(row.get('alipay_flow_no') or ''), [])
                if flow.get('reconciliation_type') == 'platform_fee'
                and flow.get('platform_order_no') == oid
                and str(flow.get('remark') or '') == reason
                and mirrors.get(f'alipay:{flow["id"]}', {}).get('amount_cents') == amount
                and mirrors.get(f'alipay:{flow["id"]}', {}).get('order_id') == oid]
            if len(matches) != 1:
                continue
            flow = matches[0]
            mirror = mirrors.get(f'alipay:{flow["id"]}')
            component = self.components_by_id.get(key)
            if (not mirror or not component or mirror['order_id'] != oid
                    or flow.get('reconciliation_type') != 'platform_fee'
                    or flow.get('platform_order_no') != oid
                    or '基础软件服务费' not in reason or reason != str(flow.get('remark') or '')
                    or self.amount(row, 'direct_compensation', key) != mirror['amount_cents']):
                continue
            component.update(estimate_cents=0, conservative_cents=0,
                actuals=[{'id':key+':deduplicated', 'start':0, 'quantity':1,
                    'amount_cents':0, 'final':True, 'evidence':{
                        'basis':'exact_platform_fee_mirror_not_aftersales',
                        'source_ids':[f'after_sales:{row["id"]}', f'alipay_flows:{flow["id"]}', mirror['source_id']],
                        'covered_component_id':f'order:{oid}:platform',
                        'original_amount_cents':mirror['amount_cents']}}])
            component['source_basis'].update(deduplication_confirmed=True,
                original_amount_cents=mirror['amount_cents'],
                covered_component_id=f'order:{oid}:platform',
                treatment='同一基础软件服务费已计入平台费用，自动生成的售后副本不再扣费')

    def run(self):
        self.normalize_orders()
        self.normalize_fixed()
        self.normalize_cash()
        self.normalize_purchases()
        self.normalize_period_expenses()
        self.normalize_payment_evidence()
        self.inactive_return_freight()
        from app.services.promotion_statement import verified_topups
        for eid, receipt in verified_topups(self.tables, self.source.get('promotion_statement_evidence'), self.as_of).items():
            event = self.cash_by_id.get(eid)
            if (event and event.get('source_category') == 'promotion' and not event.get('transfer_id')
                    and event['amount_cents'] == -receipt['amount_cents']
                    and eid not in self.claimed_expense_flows and eid not in self.budget_cash_ids):
                event['promotion_deposit'] = receipt
        from app.services.unified_finance_settlement_evidence import clear_phone_installations, clear_salary_receipts
        clear_salary_receipts(self)
        self.normalize_flow_expenses()
        clear_phone_installations(self)
        self.normalize_receivables()
        self.deduplicate_platform_fee_aftersales()
        from app.services.unified_finance_historical_expenses import normalize as historical_expenses
        historical_expenses(self)
        self.clear_sales_tax()
        from app.services.unified_finance_settlement_evidence import clear_annual_rent
        clear_annual_rent(self)
        from app.services.unified_finance_platform_extras import normalize as platform_extras
        platform_extras(self)
        from app.services.unified_finance_cash_direction import link_balance_pairs
        link_balance_pairs(self)
        self.n["parameter_snapshot"] = [{"id":"rules","rules":copy.deepcopy(self.n["order_rule_parameters"])}]
        cost_policy.freeze(self)
        self.add_source_coverage()
        from app.services.unified_finance_classification import rule_rows
        self.n['classification_rules'] = rule_rows(self.n['cash_events'])
        if not self.tables.get("parts_monthly_recon"):
            self.gap("supplier_monthly_bills_missing", "配件月结实际账单未齐，玻璃/轨道预估不能视为已结清",
                     action="取得供应商逐月账单，按单据明细与付款分摊核销；保留已有订单预估")
        for name in self.source.get("missing_tables", []):
            self.gap("source_table_missing", f"缺源表{name}，空列表不是已知零记录", key=name)
        return self.n

    def add_source_coverage(self):
        order_reasons, cash_reasons = Counter(), Counter()
        included_orders = {row['id'] for row in self.n['orders']}
        included_cash = {row['source_id'] for row in self.n['cash_events']}
        for row in self.tables.get('orders', []):
            day=iso_day(row.get('order_date'))
            identity=str(row.get('order_no') or row.get('id'))
            if identity in included_orders: reason='included'
            elif not day: reason='missing_order_date'
            elif day>self.as_of: reason='after_cutoff'
            elif row.get('is_refill'): reason='refill_separate_business_source'
            elif row.get('status') in {'pending_payment','cancelled','closed'}: reason='inactive_not_a_sale'
            else:
                try: amount=money_cents(row.get('paid_amount'))
                except ValueError: amount=None
                reason='missing_paid_amount' if amount is None else 'nonpositive_paid_amount'
            order_reasons[reason]+=1
        undated_out,undated_in,invalid_undated=0,0,0
        for row in self.tables.get('alipay_flows', []):
            day=iso_day(self.cash_timestamp(row))
            if f"alipay_flows:{row.get('id')}" in included_cash:reason='included'
            elif not day:
                reason='missing_transaction_date'
                try: amount=money_cents(row.get('amount'))
                except ValueError: amount=None
                if amount is None:invalid_undated+=1
                elif amount<0:undated_out-=amount
                else:undated_in+=amount
            elif day>self.as_of:reason='after_cutoff'
            else:reason='duplicate_or_invalid_amount'
            cash_reasons[reason]+=1
        self.n['source_coverage']=[
            {'id':'orders','source_table':'orders','counts':dict(order_reasons),'total_count':sum(order_reasons.values()),
             'normalized_count':len(self.n['orders']),'report_year':self.year,'as_of':self.as_of},
            {'id':'cash_events','source_table':'alipay_flows','counts':dict(cash_reasons),'total_count':sum(cash_reasons.values()),
             'normalized_count':len(self.n['cash_events']),'report_year':self.year,'as_of':self.as_of,
             'original_missing_date_count':sum(not iso_day(r.get('transaction_time')) for r in self.tables.get('alipay_flows', [])),
             'verified_date_recovery_count':len(self.cash_date_overrides),
             'undated_known_outflow_cents':undated_out,'undated_known_inflow_cents':undated_in,
             'undated_invalid_amount_count':invalid_undated,'undated_is_zero':False}]
        if cash_reasons['missing_transaction_date']:
            self.gap('undated_cash_events',f"{cash_reasons['missing_transaction_date']}条流水缺实际交易日期，不能默认为本年、旧年或截至日已核清",
                key='alipay_flows',blocking=True,action='从原账单补真实交易日期，再进入同一份全历史资金账；不补造期初余额')


def build_snapshot(db=None, *, snapshot_path=None, supplements_path=None,
                   source: Mapping | None = None, supplements: Mapping | None = None,
                   as_of: str | date | None = None, year: int | None = None,
                   fixed_cost_rules: Mapping | None = None,
                   financial_history_start_year: int | None = None,
                   date_evidence: Mapping | None = None,
                   product_lineage_evidence: Mapping | None = None,
                   cash_direction_evidence: Mapping | None = None, income_settings: Mapping | None = None) -> dict:
    """Normalize a clean SQLAlchemy Session OR saved audit JSON, without writes."""
    from app.services.unified_finance_source_catalog import (
        SOURCE_TABLES as CATALOG_SOURCE_TABLES, build_catalog_sources,
        status_aggregates, catalog_record_counts,
    )
    if db is not None and (source is not None or snapshot_path is not None):
        raise ValueError("choose Session or frozen source, not both")
    if db is None and source is None and snapshot_path is None:
        raise ValueError("an explicit Session or frozen snapshot is required")
    raw = (snapshot_from_session(db) if db is not None else
           copy.deepcopy(dict(source)) if source is not None else _load(snapshot_path))
    if cash_direction_evidence is not None:
        raw['cash_direction_evidence'] = copy.deepcopy(dict(cash_direction_evidence))
    extra = copy.deepcopy(dict(supplements or _load(supplements_path)))
    tables = dict(raw.get("tables") or {})
    for name, rows in (extra.get("tables") or {}).items():
        if name in tables and _digest(tables[name]) != _digest(rows):
            raise ValueError(f"conflicting overlapping source table: {name}")
        tables[name] = rows
    flows = tables.get("alipay_flows", [])
    _flag_wallet_recipient_conflicts(flows, {r.get("id"): r.get("counterparty_account") for r in flows})
    permitted_tables = set(SOURCE_TABLES) | set(CATALOG_SOURCE_TABLES)
    raw["tables"] = {name: _jsonable([
        {k:v for k,v in row.items() if k in SOURCE_COLUMN_ALLOWLIST[name]}
        for row in rows] if name in SOURCE_COLUMN_ALLOWLIST else rows)
        for name, rows in tables.items() if name in permitted_tables}
    del tables
    # A saved batch contains the parameters read from Feishu. The DB allowlist
    # intentionally excludes those overlays and cannot serve as a replay filter.
    optional = {"fin_xhs_cost_parity", "fin_install_service_period", parameters.KEY,
                cost_policy.KEY, *cost_policy.PRICE_KEYS, *cost_policy.FEE_DEFAULTS}
    saved = db is None and raw.get("schema_version") == SCHEMA_VERSION and raw.get("financial_source_version")
    allowed = SETTING_KEYS | optional if saved else SETTING_KEYS
    raw["settings"] = [_jsonable(r) for r in raw.get("settings", [])
                       if r.get("key") in allowed and not r.get("is_secret")]
    if saved:
        keys = [r["key"] for r in raw["settings"]]
        if len(keys) != len(set(keys)):
            raise ValueError("冻结参数重复，无法复算")
        if parameters.KEY in keys and income_settings is None:
            missing = {"fin_install_service_period", "fin_xhs_cost_parity"} - set(keys)
            if missing:
                raise ValueError("冻结参数总表缺少渠道或安装开关")
    if income_settings is not None:
        if set(income_settings)-{*income_policy.KEYS, income_policy.DATE_KEY, *optional} or not set(income_policy.KEYS)<=set(income_settings):
            raise ValueError("渠道配置字段不完整")
        raw["settings"] = [r for r in raw["settings"] if r["key"] not in income_settings]
        raw["settings"].extend({"key":k, "value_plain":income_settings[k]} for k in sorted(income_settings))
    status_evidence = status_aggregates(raw)
    if as_of is not None and not iso_day(as_of):
        raise ValueError("explicit source cutoff is invalid")
    cutoff = iso_day(as_of) if as_of is not None else (iso_day(raw.get("as_of")) or iso_day(raw.get("observed_at")))
    if not cutoff:
        raise ValueError("source cutoff is unknown; provide as_of explicitly")
    year = int(cutoff[:4]) if year is None else year
    if not isinstance(year, int) or isinstance(year, bool) or not 2000 <= year <= 2100:
        raise ValueError("invalid replay year")
    if db is not None:
        from app.services.unified_finance_period_control import legacy_enterprise_archives
        archive = legacy_enterprise_archives(raw["tables"])
        if archive:
            evidence = raw.get("cash_direction_evidence") or {"schema": "panse.phone-repayment-evidence.v1"}
            raw["cash_direction_evidence"] = dict(evidence, enterprise_archive=archive)
    supplied_rules = fixed_cost_rules if fixed_cost_rules is not None else raw.get("fixed_cost_rules")
    normalizer = _Normalizer(raw, cutoff, year, fixed_cost_rules=supplied_rules,
                            financial_history_start_year=financial_history_start_year,
                            date_evidence=date_evidence if date_evidence is not None else raw.get("date_evidence"),
                            product_lineage_evidence=product_lineage_evidence if product_lineage_evidence is not None else raw.get('product_lineage_evidence'))
    normalized = normalizer.run()
    monthly_bill_evidence = _jsonable(raw.get('supplier_monthly_bill_evidence') or extra.get('supplier_monthly_bill_evidence') or [])
    source_identity = {"tables": raw["tables"], "settings": raw["settings"], "fixed_cost_rules": normalizer.fixed_cost_rules,
                           "cash_direction_evidence": raw.get('cash_direction_evidence'),
                           "installation_match_evidence": raw.get('installation_match_evidence'),
                           "purchase_cost_evidence": raw.get('purchase_cost_evidence', []),
                           "date_evidence": normalizer.date_evidence,
                           "product_lineage_evidence":normalizer.product_lineage_evidence}
    if raw.get("promotion_statement_evidence"):
        source_identity["promotion_statement_evidence"] = raw["promotion_statement_evidence"]
    if raw.get("verified_tax_evidence"):
        source_identity["verified_tax_evidence"] = raw["verified_tax_evidence"]
    if raw.get("verified_rent_evidence"):
        source_identity["verified_rent_evidence"] = raw["verified_rent_evidence"]
    if raw.get("verified_material_offsets"):
        source_identity["verified_material_offsets"] = raw["verified_material_offsets"]
    if raw.get("verified_freight_splits"):
        source_identity["verified_freight_splits"] = raw["verified_freight_splits"]
    if raw.get("verified_historical_splits"):
        source_identity["verified_historical_splits"] = raw["verified_historical_splits"]
    if monthly_bill_evidence:
        source_identity['supplier_monthly_bill_evidence'] = monthly_bill_evidence
    if status_evidence:
        source_identity['catalog_status_aggregates'] = status_evidence
    fingerprint = _digest(source_identity)
    fin_id = {"tables": financial_tables({name: raw["tables"].get(name) for name in SOURCE_TABLES}),
              "cash_direction_evidence": raw.get('cash_direction_evidence'),
              "installation_match_evidence": raw.get('installation_match_evidence'),
              "purchase_cost_evidence": raw.get('purchase_cost_evidence', []),
              "settings": raw["settings"], "fixed_cost_rules": normalizer.fixed_cost_rules,
              "date_evidence": normalizer.date_evidence,
              "product_lineage_evidence":normalizer.product_lineage_evidence}
    if raw.get("promotion_statement_evidence"):
        fin_id["promotion_statement_evidence"] = raw["promotion_statement_evidence"]
    if raw.get("verified_tax_evidence"):
        fin_id["verified_tax_evidence"] = raw["verified_tax_evidence"]
    if raw.get("verified_rent_evidence"):
        fin_id["verified_rent_evidence"] = raw["verified_rent_evidence"]
    if raw.get("verified_material_offsets"):
        fin_id["verified_material_offsets"] = raw["verified_material_offsets"]
    if raw.get("verified_freight_splits"):
        fin_id["verified_freight_splits"] = raw["verified_freight_splits"]
    if raw.get("verified_historical_splits"):
        fin_id["verified_historical_splits"] = raw["verified_historical_splits"]
    if monthly_bill_evidence:
        fin_id['supplier_monthly_bill_evidence'] = monthly_bill_evidence
    financial_fingerprint = _digest(fin_id)
    result = {"schema_version": SCHEMA_VERSION, "batch_id": f"source-{cutoff}-{fingerprint[:16]}",
            "as_of": cutoff, "months": normalizer.months, "source_version": fingerprint,
            "financial_source_version": financial_fingerprint,
            "year": year, "fixed_cost_rules": normalizer.fixed_cost_rules,
            "date_evidence": normalizer.date_evidence,
            "product_lineage_evidence":normalizer.product_lineage_evidence,
            "scope": {"profit_year": year, "profit_months": normalizer.months, "cash_as_of": cutoff,
                      "history_mode": "all_available_dated_facts", "financial_history_start_year": normalizer.history_start_year,
                      "undated_cash_count": normalized['source_coverage'][1]['counts'].get('missing_transaction_date',0)},
            "formula_version": FORMULA_VERSION, "observed_at": raw.get("observed_at"),
            "source_code_version": raw.get("version"), "source_mode": "session" if db is not None else "frozen",
            "tables": raw["tables"], "settings": raw["settings"], "normalized": normalized,
            "purchase_cost_evidence": _jsonable(raw.get('purchase_cost_evidence', [])),
            "installation_match_evidence": _jsonable(raw.get('installation_match_evidence')),
            "cash_direction_evidence": _jsonable(raw.get('cash_direction_evidence')),
            "read_only": True, "business_writes": False,
            "source_counts": catalog_record_counts(raw),
            "consistency": raw.get("consistency", "frozen_files"),
            "supplement_observed_at": extra.get("observed_at")}
    if raw.get("promotion_statement_evidence"):
        result["promotion_statement_evidence"] = raw["promotion_statement_evidence"]
    if raw.get("verified_tax_evidence"):
        result["verified_tax_evidence"] = raw["verified_tax_evidence"]
    if raw.get("verified_rent_evidence"):
        result["verified_rent_evidence"] = raw["verified_rent_evidence"]
    if raw.get("verified_material_offsets"):
        result["verified_material_offsets"] = raw["verified_material_offsets"]
    if raw.get("verified_freight_splits"):
        result["verified_freight_splits"] = raw["verified_freight_splits"]
    if raw.get("verified_historical_splits"):
        result["verified_historical_splits"] = raw["verified_historical_splits"]
    if monthly_bill_evidence:
        result['supplier_monthly_bill_evidence'] = monthly_bill_evidence
    if status_evidence:
        result['catalog_status_aggregates'] = status_evidence
    result["source_datasets"] = build_source_datasets(result)
    result["source_datasets"].update(build_catalog_sources(snapshot=result))
    return result


_EXTRA_DATASETS = (
    "ai_status", "business_relationship_status", "competitor_prices", "custom_quote_logs",
    "customer_status", "data_catalog_status", "data_exceptions", "export_status",
    "feishu_status", "field_changes", "financial_settings", "forecast_results", "import_jobs",
    "knowledge_status", "npd_projects", "prepay_ledger", "producibility_results", "product_bom",
    "recon_snapshots", "sales_daily_rollup", "supplier_deliveries", "system_status",
    "taobao_listings", "web_agent_status", "wood_losses",
)
_RECON_RULES = (
    "factory_payment", "install_fee", "promotion", "refill_compensation", "inventory_value",
    "logistics_fee", "packing_payment", "revenue_alipay", "operating_expense", "purchase_payment",
    "refill_commission_payout", "refill_express_payout", "aftersales_payout", "refund_reconciliation",
    "ledger_check",
)
_DISPLAY_FIELDS = {
    "id", "order_no", "platform_order_no", "sub_order_no", "related_order_no", "matched_order_no",
    "source_order_id", "parent_item_id", "source_file_id", "purchase_no", "material_code",
    "product_code", "sku_code", "category", "cost_category", "expense_type", "flow_type",
    "status", "payment_status", "reconciliation_status", "reconciliation_type", "row_type",
    "qty", "qty_per_product", "quantity", "unit", "warehouse", "is_custom", "is_refill",
    "excluded", "resolved", "voided_at", "factory_cost_type", "settlement_month",
    "period_start", "period_end", "period_year", "period_month", "year_month", "bill_month",
    "active_from", "active_to", "order_date", "ship_date", "purchase_date", "payment_date",
    "record_date", "transaction_date", "transaction_time", "bill_date", "row_date",
    "as_of_date", "effective_from", "created_at", "updated_at", "date", "processed_at",
    "is_customer_delayed", "customer_shipping_month", "physical_qty", "locked_qty",
    "defective_qty", "source", "amount_kind", "disposition", "resolution_kind",
}
_MONEY_FIELDS = {
    "amount", "income", "expense", "balance", "opening_balance", "closing_balance",
    "paid_amount", "refund_amount", "total_amount", "unit_price", "price", "cost",
    "freight", "freight_amount", "packing_fee", "bill_amount", "paid_amount",
    "order_amount", "factory_bill_amount", "expected_amount", "settle_price", "actual_total",
    "theoretical_cost", "actual_cost", "actual_parts", "actual_packing", "actual_logistics",
    "actual_install", "actual_freight", "est_parts", "est_packing", "est_logistics", "est_install",
    "wood_cost_est", "physical_cost", "wood_cost", "external_parts_cost", "packaging_cost",
    "factory_cost", "logistics_cost", "install_cost", "accounting_cost", "platform_fee",
    "tax", "other_fee", "total_cost", "monthly_cost", "compensation_fee", "good_review_refund",
    "in_platform_total", "direct_compensation", "second_visit_fee", "return_pack_freight",
    "out_platform_total", "refill_freight", "wanshifu_deduction", "factory_compensation",
    "logistics_compensation", "shop_received_amount", "buyer_payable_amount", "install_fee",
    "upstairs_fee", "list_price", "daily_price", "mid_promo", "big_promo", "small_promo",
}


def build_source_datasets(snapshot: Mapping[str, Any], bindings=None) -> dict:
    """Strict field allowlist for catalog tables. Never return free-text notes/PII.

    A source preview is not a reconciliation result. Unimplemented rule outputs
    explicitly say not_connected; no legacy rule runner is invoked to fill them.
    """
    names = set(SOURCE_TABLES) | set(_EXTRA_DATASETS)
    names.update(f"reconciliation__{rule}" for rule in _RECON_RULES)
    for binding in bindings or []:
        value = binding.get("dataset", "")
        if value.startswith("source__"):
            names.add(value[len("source__"):])
    result = {}
    for name in sorted(names):
        table = "bom_lines" if name == "product_bom" else name
        connected = table in snapshot["tables"]
        source_rows = snapshot["tables"].get(table, [])
        rows = []
        if name == "financial_settings":
            connected = True
            rows = [{"key": r["key"], "value": r.get("value_plain")}
                    for r in snapshot.get("settings", [])]
        elif name == 'temporary_campaign_versions':
            executions=snapshot['tables'].get('temporary_campaign_executions',[])
            for version in source_rows:
                payload=version.get('payload') or {}
                config=payload.get('config') or {}
                if version.get('kind')=='pricing':
                    for index, item in enumerate(payload.get('rows',[])):
                        exact=[e for e in executions if e.get('version_id')==version['id']
                               and e.get('item_id')==item.get('item_id') and e.get('sku_id')==item.get('sku_id')]
                        latest=max(exact,key=lambda e:str(e.get('created_at') or '')) if exact else {}
                        row={'source_id':f"temporary_campaign_versions:{version['id']}:{index}",
                             'name':str(config.get('name') or version.get('series'))+' / '+str(item.get('sku_code') or item.get('sku_id') or index),
                             'date':config.get('start_at'),'end_at':config.get('end_at'),
                             'category':'临时活动价格','version_id':version['id'],'revision':version['revision'],
                             'item_id':item.get('item_id'),'sku_id':item.get('sku_id'),'sku_code':item.get('sku_code'),
                             'status':latest.get('status') or item.get('execution_status') or '未执行',
                             'formula':item.get('formula'),'treatment':'售价依据；不额外计入收入或费用'}
                        for key in ('original_target','target_price','increase','actual_signup_price','official_discount','new_single_discount'):
                            row[key+'_cents']=money_cents(item.get(key))
                        rows.append(row)
                elif version.get('kind')=='coupon_policy':
                    for index, window in enumerate(payload.get('windows',[])):
                        rows.append({'source_id':f"temporary_campaign_versions:{version['id']}:window:{index}",
                            'name':'消费券承担规则','date':window['start_date'],'end_at':window['end_date'],
                            'category':'消费券规则','mode':window['mode'],'estimate_rate':window['estimate_rate'],
                            'version_id':version['id'],'revision':version['revision']})
        else:
            for source_row in source_rows:
                row = {k: v for k, v in source_row.items() if k in _DISPLAY_FIELDS
                       and not isinstance(v, (dict, list))}
                for key in _MONEY_FIELDS & source_row.keys():
                    try:
                        row[f"{key}_cents"] = money_cents(source_row[key])
                    except ValueError:
                        row[f"{key}_cents"] = None
                row["source_id"] = f"{table}:{source_row.get('id')}"
                rows.append(row)
        result[f"source__{name}"] = {
            "status": ("connected" if rows else "connected_empty") if connected else "not_connected",
            "rows": rows, "total": len(rows), "source_table": table,
            "source_version": snapshot["source_version"], "as_of": snapshot["as_of"],
            "financial_status": "source_only_not_reconciled",
            "message": "只读源资料，未表示已核平" if connected else "此入口尚未接入统一只读计算，不能视为零记录或已核平",
        }
    return result


def load_frozen_snapshot(snapshot_path, *, supplements_path=None, as_of=None, year=None, **kwargs):
    return build_snapshot(snapshot_path=snapshot_path, supplements_path=supplements_path,
                          as_of=as_of, year=year, **kwargs)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Offline finance source replay; no database or business writes")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--supplements")
    parser.add_argument("--as-of")
    parser.add_argument("--year", type=int)
    args = parser.parse_args()
    result = build_snapshot(snapshot_path=args.snapshot, supplements_path=args.supplements,
                            as_of=args.as_of, year=args.year)
    print(json.dumps({"batch_id": result["batch_id"], "as_of": result["as_of"],
        "months": result["months"], "source_counts": result["source_counts"],
        "normalized_counts": {k: len(v) for k, v in result["normalized"].items()},
        "business_writes": False}, ensure_ascii=False, indent=2))
