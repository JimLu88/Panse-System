"""Evidence for old reporting only. No mutation of orders, prices or statements."""
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from sqlalchemy import select

from app.models.order import Order, OrderDetail
from app.services.unified_finance_custom_estimate import (
    CUSTOM_SPECS, closed_custom_input, missing_custom_formula,
)
from app.services.unified_finance_pricing import (
    composite_reserve, money_cents, positive_quantity, resolve_order_pricing,
)


def _fields(o, names):
    return {key: getattr(o, key, None) for key in names.split()}


def _rule_values(db, names):
    from app.services.unified_finance_order_rules import load_rule_parameters
    from app.services.settings_service import get
    return load_rule_parameters({name: get(db, name, env_fallback=False) for name in names})


def missing_import_cost(db, o, old):
    """Only a blank ordinary calculation is eligible. Never combine with actuals."""
    if (old["cap_mode"] not in ("none", "非产品归零") or old["final"] != 0 or o.is_refill
            or o.status not in {"signed", "shipped", "paid", "completed"}
            or o.refund_amount or not o.paid_amount or o.paid_amount <= 0
            or o.theoretical_cost or o.parts_override or o.custom_surcharge is not None
            or any(getattr(o, key) is not None for key in
                   ("actual_cost", "actual_parts", "actual_logistics", "actual_install", "actual_packing"))
            or any((o.actual_freight, o.install_fee, o.upstairs_fee, o.wood_cost_est, o.est_parts))
            or not (o.sku_code or o.sku in CUSTOM_SPECS)):
        return
    from app.models.pricing import PricingSku
    from app.models.pricing_version import PricingSkuVersion
    from app.models.purchase_cost_link import PurchasedProduct

    data = _fields(o, "order_no order_date sku_code sku product_code paid_amount refund_amount "
                   "buyer_freight buyer_payable_amount status qty is_custom is_refill theoretical_cost "
                   "seller_memo buyer_message remark")
    columns = "order_no sub_order_no product_name source sku_code sku_name qty amount refund_amount refund_status line_status"
    imports = select(OrderDetail).where(OrderDetail.source == "import", OrderDetail.bom_material_code.is_(None))
    lines = [_fields(r, columns) for r in db.scalars(imports.where(OrderDetail.order_no == o.order_no))]
    children = [r for r in lines if r["sub_order_no"] != o.order_no]
    if not children or any(not r["sub_order_no"] or not positive_quantity(r["qty"])
                           or not r["amount"] or r["amount"] < 0 or r["refund_amount"]
                           or r["line_status"] in ("closed", "cancelled", "refunded")
                           or r["refund_status"] not in (None, "", "没有申请退款") for r in children):
        return
    codes = {r["sku_code"] for r in children if r["sku_code"]}
    tables = {"order_details": lines}
    if not codes and o.sku in CUSTOM_SPECS:
        price = resolve_order_pricing(data, tables)
        verified = closed_custom_input(data, lines, price)
        if not verified or price.get("issues") != ["child_product_version_unproven"]:
            return
        params = _rule_values(db, ("fin_custom_pct", "fin_custom_min"))
        operands = missing_custom_formula(verified, o.order_no, str(o.order_date)[:7], price, {}, params)
        if not operands:
            return
        # Independent Decimal calculation on the parent amount, never its line count.
        amount = (o.paid_amount * params["片段与定制比例百分数"] / Decimal(100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        return _whole(amount, "定制整单暂估", operands["formula_description"])
    if o.is_custom or o.sku_code not in codes or any(not r["sku_code"] for r in children):
        return
    if old["cap_mode"] == "非产品归零":
        from types import SimpleNamespace
        from app.services.order_cost_service import zero_cost_reason
        if any(zero_cost_reason(SimpleNamespace(sku=r["sku_name"], sku_code=r["sku_code"],
                                               product_name=r["product_name"], is_refill=False))
               for r in children):
            return
    price_fields = ("id sku_code product_code updated_at period_start period_end physical_cost "
                    "wood_cost external_parts_cost packaging_cost logistics_cost install_cost")
    for model, table in ((PricingSku, "pricing_sku"), (PricingSkuVersion, "pricing_sku_version")):
        tables[table] = [_fields(r, price_fields) for r in db.scalars(
            select(model).where(model.sku_code.in_(codes)))]
    price = resolve_order_pricing(data, tables)
    if price["status"] == "composed_children":
        parts = price["unit_components_cents"]
        if any(v is None or v < 0 for v in parts.values()) or not parts["physical"]:
            return
        if sum(parts[k] for k in ("wood", "parts", "packing", "logistics", "install")) != parts["physical"]:
            return
        total = Decimal(parts["physical"]) / 100
        if total > o.paid_amount:
            return
        return _whole(total, "子单原价暂估", price["version_id"],
                      Decimal(parts["logistics"]) / 100, Decimal(parts["install"]) / 100)
    if len(children) != 2 or price["issues"] != ["child_product_version_unproven"]:
        return
    peers = [_fields(r, columns) for r in db.scalars(imports.where(
        OrderDetail.sku_code == o.sku_code, OrderDetail.order_no != o.order_no))]
    tables["order_details"] += peers
    tables["orders"] = [_fields(r, "order_no sku_code platform qty is_custom status order_date "
                               "theoretical_cost wood_cost_est est_parts est_packing est_logistics est_install")
                        for r in db.scalars(select(Order).where(Order.sku_code == o.sku_code))]
    tables["purchased_products"] = [{"product_code": code} for code in db.scalars(select(PurchasedProduct.product_code))]
    peer = composite_reserve(dict(data, platform=o.platform), price, tables)
    if peer:
        total = Decimal(peer["table_cents"] + peer["whole_purchase_cents"]) / 100
        known = sum((v or Decimal(0)) for v in (o.est_packing, o.est_logistics, o.est_install))
        if known <= total <= o.paid_amount:
            return _whole(total, "同规格组合暂估", "历史同规格一致估值加外购整件，订单日版本待核", peer=peer)


def _whole(total, mode, note, freight=Decimal(0), install=Decimal(0), **evidence):
    return dict(factory_wood=Decimal(0), packing=Decimal(0), precap_total=total,
                estimate_part=total, final=total, logistics_component=freight,
                install_component=install, cap_mode=mode, cap_label=note, **evidence)


def _child_refunds(db, today):
    from app.models.finance import AlipayFlow
    from app.models.marketing import AfterSales
    from app.models.settlement import OrderSettlement
    from app.services.unified_finance_settlement_evidence import confirmed_child_returns
    flows = [_fields(r, "id account transaction_no transaction_time transaction_type reconciliation_type "
                        "amount balance platform_order_no related_order_no remark")
             for r in db.scalars(select(AlipayFlow).where(AlipayFlow.account.in_(("企业号", "支付宝-企业账号"))))]
    candidates = {m for f in flows if f["transaction_type"] == "交易退款"
                  for m in re.findall(r"T200P([0-9]{15,22})(?![0-9])", str(f["remark"] or ""))}
    if not candidates:
        return {}
    def subset(model, names, field="order_no", values=candidates):
        return [_fields(r, names) for r in db.scalars(select(model).where(getattr(model, field).in_(values)))]
    details = subset(OrderDetail, "order_no sub_order_no amount source")
    subids = {d["sub_order_no"] for d in details if d["sub_order_no"]}
    if subids:
        details = subset(OrderDetail, "order_no sub_order_no amount source", "sub_order_no", subids)
    tables = {"alipay_flows": flows,
              "orders": subset(Order, "order_no paid_amount refund_amount status is_refill"),
              "order_details": details,
              "order_settlements": subset(OrderSettlement, "order_no settle_time pay_no entry_type income expense description remark"),
              "after_sales": subset(AfterSales, "platform_order_no", "platform_order_no",
                                    candidates | {"T200P" + x for x in candidates})}
    return {k: (Decimal(v["amount_cents"]) / 100, Decimal(0))
            for k, v in confirmed_child_returns(tables, today.isoformat()).items()}


def report_refunds(db, *, today=None):
    """Collect exact evidence once per report, never overwrite a stored refund."""
    from app.models.finance import AlipayFlow
    from app.models.marketing import AfterSales
    from app.services.unified_finance_settlement_evidence import margin_order_id, margin_mirrors

    tz = timezone(timedelta(hours=8))
    today = today or datetime.now(tz).date()
    result = _child_refunds(db, today)
    if not _rule_values(db, ("fin_margin_refund_reclassify_on",))["保证金退款归位开关"]:
        return result
    rows = db.scalars(select(AlipayFlow).where(
        AlipayFlow.account.in_(("企业号", "支付宝-企业账号")),
        AlipayFlow.transaction_type == "其它", AlipayFlow.amount < 0,
        AlipayFlow.remark.contains("保证金退款-")))
    groups = defaultdict(dict)
    for r in rows:
        oid = margin_order_id(_fields(r, "transaction_type reconciliation_type transaction_no "
                                        "platform_order_no related_order_no remark"))
        day = r.transaction_time
        if day and day.tzinfo:
            day = day.astimezone(tz)
        if not oid or not day or day.date() > today:
            continue
        key = (r.transaction_no, r.amount, r.balance, day if r.balance is None else None)
        groups[oid][key] = (str(r.transaction_no), money_cents(-r.amount))
    if not groups:
        return result
    linked = defaultdict(list)
    for r in db.scalars(select(AfterSales).where(AfterSales.platform_order_no.in_(list(groups)))):
        linked[r.platform_order_no].append(_fields(r, "id payment_link_managed reason alipay_flow_no direct_compensation"))
    for oid, group in groups.items():
        mirrors = margin_mirrors(group.values(), linked[oid])
        mirror = sum((r["direct_compensation"] for r in linked[oid] if r["id"] in mirrors), Decimal(0))
        result[oid] = (sum((value for _, value in group.values()), 0) / Decimal(100), mirror)
    return result


def exclude_duplicate_estimates(db, o, result):
    """No purchase link. Only remove a proved duplicate, never an incurred amount."""
    if (o.is_refill or o.status not in {"signed", "completed", "shipped", "paid"}
            or not o.order_date or not o.paid_amount or o.paid_amount < 0 or o.refund_amount
            or o.parts_override or result.get("parts_evidence") or result["final"] <= 0):
        return result
    if (result["cap_mode"] == "实配件分项" and result["final"] == o.est_parts
            and o.actual_cost == o.actual_parts == o.actual_logistics == o.actual_install == o.actual_packing == 0
            and not any((o.actual_freight, o.install_fee, o.upstairs_fee))):
        return _linked_topup(db, o, result)
    if (result["cap_mode"] == "none" and not o.is_custom and o.sku_code and o.qty == 1
            and o.actual_packing is None and o.actual_parts is None
            and o.actual_cost and o.actual_cost > 0 and o.est_parts and o.est_parts > 0
            and o.actual_logistics is not None and o.actual_install is not None
            and o.est_packing and o.est_packing > 0 and o.est_packing == result["packing"]
            and result["final"] == o.actual_cost + o.est_parts + o.est_packing + o.actual_logistics + o.actual_install):
        return _retained_packing(db, o, result)
    return result


def _linked_topup(db, order, result):
    from app.models.order import FactoryOrder
    from app.services.order_financials import _legacy_physical_cost_breakdown

    def factory(no):
        return list(db.scalars(select(FactoryOrder).where(FactoryOrder.platform_order_no == no)))
    links = factory(order.order_no)
    if len(links) != 1 or links[0].voided_at or links[0].factory_cost_type != "same_order_topup":
        return result
    ref = links[0].related_primary_order_no
    notes = " ".join(str(v or "") for v in (order.remark, order.seller_memo, order.buyer_message))
    if (not ref or ref == order.order_no or links[0].factory_bill_amount != 0
            or not re.search(r"(?<!\d)" + re.escape(ref) + r"(?!\d)", notes)):
        return result
    primary = db.scalar(select(Order).where(Order.order_no == ref))
    if (not primary or primary.platform != order.platform or not primary.platform or primary.is_refill
            or primary.status not in {"signed", "shipped", "paid", "completed"}
            or not primary.order_date or primary.order_date > order.order_date
            or not primary.paid_amount or primary.paid_amount <= order.paid_amount
            or primary.refund_amount or not primary.est_parts or primary.est_parts < 0):
        return result
    mains = factory(ref)
    if len(mains) != 1 or mains[0].voided_at or mains[0].factory_cost_type != "normal":
        return result
    original = _legacy_physical_cost_breakdown(primary, db, allow_regular_size=False)
    if original["final"] < primary.est_parts or original["final"] <= 0:
        return result
    return _whole(Decimal(0), "主单已计配件", f"工厂补差关联 {ref}，本单五项实账为零，保留本单收入及费用")


def _retained_packing(db, order, result):
    """Only the shipped child's dated price supplies the remaining packaging estimate."""
    from app.models.pricing_version import PricingSkuVersion as V
    lines = list(db.scalars(select(OrderDetail).where(
        OrderDetail.source == "import", OrderDetail.bom_material_code.is_(None),
        OrderDetail.order_no == order.order_no)))
    if len(lines) < 3:
        return result
    parents = [x for x in lines if x.sub_order_no == order.order_no]
    children = [x for x in lines if x.sub_order_no != order.order_no]
    if (len(parents) != 1 or parents[0].sku_code or not parents[0].refund_amount
            or parents[0].refund_amount <= 0 or parents[0].amount != order.paid_amount + parents[0].refund_amount
            or len({x.sub_order_no for x in children}) != len(children)
            or any(not x.sub_order_no or not x.amount or x.amount < 0 or not x.sku_code for x in children)):
        return result
    kept = [x for x in children if x.line_status in {"signed", "shipped", "completed"}
            and x.sku_code == order.sku_code and x.qty == 1 and not x.refund_amount
            and x.amount == order.paid_amount and x.refund_status in (None, "", "没有申请退款")]
    returned = [x for x in children if x.line_status == "cancelled" and x.refund_status == "退款成功"
                and x.refund_amount == x.amount]
    if (len(kept) != 1 or len(returned) != len(children)-1
            or sum(x.amount for x in returned) != parents[0].refund_amount
            or not _rule_values(db, ("fin_suborder_refund_exclude_on",))["多子单退货剔除开关"]):
        return result
    versions = list(db.scalars(select(V).where(V.sku_code == order.sku_code, V.period_start <= order.order_date,
                                              V.period_end > order.order_date)))
    if len(versions) != 1:
        return result
    v = versions[0]
    parts = (v.wood_cost, v.external_parts_cost, v.packaging_cost, v.logistics_cost, v.install_cost)
    if (any(x is None or x < 0 for x in parts) or sum(parts) != v.physical_cost
            or v.physical_cost != order.theoretical_cost or v.wood_cost != order.actual_cost
            or v.external_parts_cost != order.est_parts or not 0 < v.packaging_cost < order.est_packing):
        return result
    delta = order.est_packing - v.packaging_cost
    return dict(result, packing=v.packaging_cost, final=result["final"] - delta,
                precap_total=result["precap_total"] - delta,
                cap_label="退款子单已剔除，按实发规格订单日版本保留打包预估")
