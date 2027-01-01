"""Evidence for old reporting only. No mutation of orders, prices or statements."""
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from typing import NamedTuple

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


class NetSettlementRefund(NamedTuple):
    paid: Decimal
    recorded: Decimal


class VerifiedSplitRefund(NamedTuple):
    total: Decimal
    recorded: Decimal


def _child_refunds(db, today, *, include_margin=False):
    from app.models.aftersales_payment import AfterSalesPaymentLink
    from app.models.finance import AlipayFlow
    from app.models.marketing import AfterSales
    from app.models.settlement import OrderSettlement
    from app.services.unified_finance_settlement_evidence import confirmed_child_returns, margin_order_id, split_margin_proof
    flows = [_fields(r, "id account transaction_no transaction_time transaction_type reconciliation_type "
                        "amount balance platform_order_no related_order_no remark")
             for r in db.scalars(select(AlipayFlow).where(AlipayFlow.account.in_(("企业号", "支付宝-企业账号"))))]
    candidates = {m for f in flows if f["transaction_type"] == "交易退款"
                  for m in re.findall(r"T200P([0-9]{15,22})(?![0-9])", str(f["remark"] or ""))}
    aggregate = set(db.scalars(select(OrderSettlement.order_no).where(
        OrderSettlement.entry_type == "交易退款(售后)", OrderSettlement.source.in_(("wechat", "agent")),
        OrderSettlement.order_no.isnot(None))))
    aggregate.update(db.scalars(select(Order.order_no).where(
        Order.refund_amount > 0, Order.buyer_freight > 0, Order.paid_amount > 0,
        Order.buyer_payable_amount + Order.buyer_freight == Order.paid_amount + Order.refund_amount)))
    candidates.update(aggregate)
    groups = defaultdict(list)
    if include_margin:
        for flow in flows:
            if oid := margin_order_id(flow):
                groups[oid].append(flow)
        candidates.update(oid for oid, rows in groups.items() if len(rows) == 2)
    if not candidates:
        return {}
    def subset(model, names, field="order_no", values=candidates):
        return [_fields(r, names) for r in db.scalars(select(model).where(getattr(model, field).in_(values)))]
    line_fields = "order_no sub_order_no amount source line_status refund_amount"
    details = subset(OrderDetail, line_fields)
    subids = {d["sub_order_no"] for d in details if d["sub_order_no"]}
    if subids:
        details = subset(OrderDetail, line_fields, "sub_order_no", subids)
    tables = {"alipay_flows": flows,
              "orders": subset(Order, "order_no paid_amount refund_amount status is_refill platform ship_date refund_date"),
              "order_details": details,
              "order_settlements": subset(OrderSettlement, "order_no settle_time pay_no entry_type income expense description remark"),
              "after_sales": subset(AfterSales, "platform_order_no", "platform_order_no",
                                    candidates | {"T200P" + x for x in candidates})}
    result = {k: (Decimal(v["amount_cents"]) / 100, Decimal(0))
              for k, v in confirmed_child_returns(tables, today.isoformat()).items()}
    if aggregate:
        from app.services.unified_finance_settlement_evidence import aggregate_partial_refunds
        evidence = {
            "orders": subset(Order, "order_no platform status is_refill order_date paid_amount refund_amount "
                             "refund_date shop_received_amount compensation_fee compensation_total good_review_refund "
                             "buyer_freight buyer_payable_amount customer_confirmed_date",
                             values=aggregate),
            "order_details": subset(OrderDetail, "order_no sub_order_no refund_amount refund_status "
                                    "line_status source amount", values=aggregate),
            "order_settlements": subset(OrderSettlement, "id order_no source settle_time pay_no entry_type "
                                        "income expense remark", values=aggregate),
            "after_sales": [{"platform_order_no": k} for k in db.scalars(select(AfterSales.platform_order_no))],
            "alipay_flows": [dict(r) for r in db.execute(select(
                AlipayFlow.transaction_type, AlipayFlow.reconciliation_type, AlipayFlow.related_order_no,
                AlipayFlow.platform_order_no, AlipayFlow.remark)).mappings()],
        }
        for oid, proof in aggregate_partial_refunds(evidence, today.isoformat()).items():
            amount = Decimal(proof["amount_cents"]) / 100
            if proof.get("already_net"):
                result.setdefault(oid, NetSettlementRefund(Decimal(proof["receipt_cents"]) / 100, amount))
            else:
                result.setdefault(oid, (amount, Decimal(0)))
    for order in tables["orders"]:
        oid = order["order_no"]
        debits = groups.get(oid, ())
        if len(debits) != 2 or not order.get("refund_amount"):
            continue
        tx = debits[0]["transaction_no"]
        tables["after_sales"] = [_fields(r, "id platform_order_no payment_link_managed reason alipay_flow_no "
            "direct_compensation out_platform_total status second_inbound_confirmed") for r in db.scalars(
                select(AfterSales).where(AfterSales.platform_order_no.in_([oid, "T200P"+oid])
                                         | (AfterSales.alipay_flow_no == tx)))]
        tables["after_sales_payment_links"] = [_fields(r, "after_sales_id alipay_flow_id") for r in db.scalars(
            select(AfterSalesPaymentLink).where(
                AfterSalesPaymentLink.after_sales_id.in_([a["id"] for a in tables["after_sales"]])
                | AfterSalesPaymentLink.alipay_flow_id.in_([d["id"] for d in debits])))]
        proof = split_margin_proof(tables, order, debits, today.isoformat())
        if proof:
            result[oid] = VerifiedSplitRefund(Decimal(proof["amount_cents"]) / 100, order["refund_amount"])
    return result


def report_refunds(db, *, today=None):
    """Collect exact evidence once per report, never overwrite a stored refund."""
    from app.models.finance import AlipayFlow
    from app.models.marketing import AfterSales
    from app.services.unified_finance_settlement_evidence import margin_order_id, margin_mirrors

    tz = timezone(timedelta(hours=8))
    today = today or datetime.now(tz).date()
    enabled = _rule_values(db, ("fin_margin_refund_reclassify_on",))["保证金退款归位开关"]
    result = _child_refunds(db, today, include_margin=bool(enabled))
    if not enabled:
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
        if isinstance(result.get(oid), VerifiedSplitRefund):
            continue
        mirrors = margin_mirrors(group.values(), linked[oid])
        mirror = sum((r["direct_compensation"] for r in linked[oid] if r["id"] in mirrors), Decimal(0))
        result[oid] = (sum((value for _, value in group.values()), 0) / Decimal(100), mirror)
    return result


def confirmed_zero_parts(order):
    """A recorded zero is not proof without the specific reviewed disposition."""
    if (getattr(order, "actual_parts", None) != 0 or getattr(order, "est_parts", None) != 0
            or getattr(order, 'parts_override', None)):
        return False
    last = (getattr(order, 'remark', None) or '').strip().splitlines()[-1:]
    if not last:
        return False
    approved = re.fullmatch(r'\d{4}-\d\d-\d\d 用户核定：木作([\d.]+)元、打包([\d.]+)元、配件及其他0元；配件为明确零值，不再按缺成本兜底。',last[0])
    panel = re.fullmatch(r'用户确认本换背板单仅计工厂账单、物流、打包：工厂([\d.]+)元，换背板运费([\d.]+)元；无额外配件和安装。打包未查到实际账单，暂沿用原估值[\d.]+元待核。共用运单\w+的[\d.]+元另待分配。',last[0])
    if not (approved or panel):
        return False
    try:
        wood, other = map(Decimal,(approved or panel).groups())
    except ArithmeticError:
        return False
    return (order.actual_cost == wood and wood > 0 and other > 0
            and (order.actual_packing == other if approved else
                 order.actual_freight == other and order.actual_install == 0))


def _reviewed_fragment(db, o, result):
    """Mirror existing confirmed source amounts; never derive a new tariff from free text."""
    from app.models.order import FactoryOrder, PartPurchase
    from app.models.finance import PackingBill, LogisticsBill, WanshifuOrder
    if (result.get('cap_mode') != '实配件分项' or o.qty != 1 or o.is_refill or o.refund_amount
            or o.status not in ('signed','completed') or not o.order_date or not o.paid_amount
            or o.paid_amount <= 0 or result.get('parts_evidence') or not o.order_no
            or any((o.install_fee, o.upstairs_fee, o.install_ticket_no, o.custom_surcharge))):
        return
    ov = o.parts_override or {}
    note = o.remark or ''
    socket = ov.get('socket_addon_confirmed') is True
    cleared = re.fullmatch(
        r'\d{4}-\d\d-\d\d按用户要求同步核对成本：商品成本([\d.]+)元（工厂单[^（）]+木作），顺丰物流([\d.]+)元。'
        r'配件本次按0计入，不代表已取得零费用采购凭据；打包、安装未查到关联账单，清除整柜预估，不新增费用。',
        note.strip().split('\n')[-1])
    if socket == bool(cleared):
        return
    factory = list(db.scalars(select(FactoryOrder).where(FactoryOrder.platform_order_no==o.order_no)))
    if (len(factory)!=1 or factory[0].voided_at or factory[0].factory_cost_type!='normal'
            or factory[0].qty!=1 or factory[0].related_primary_order_no):
        return
    for table, condition in (
        (PackingBill,(PackingBill.order_no==o.order_no)|(PackingBill.matched_order_no==o.order_no)),
        (LogisticsBill,LogisticsBill.order_no==o.order_no),
        (WanshifuOrder,WanshifuOrder.matched_order_no==o.order_no),
        (PartPurchase,PartPurchase.related_order_no.contains(o.order_no)),
    ):
        if db.scalar(select(table.id).where(condition).limit(1)) is not None:
            return
    if socket:
        qty=positive_quantity(ov.get('socket_qty'))
        try:
            unit=Decimal(str(ov.get('parts_unit_cost')))
            freight=Decimal(str(ov.get('freight_per_order')))
        except (ValueError, ArithmeticError):
            return
        if (not qty or not unit.is_finite() or not freight.is_finite() or unit<=0 or freight<=0 or ov.get('primary_order_no')
                or o.actual_cost or o.wood_cost_est or factory[0].factory_bill_amount
                or factory[0].payment_status!='unpaid' or o.actual_parts is None or o.actual_freight is None
                or o.actual_parts!=qty*unit or o.actual_freight!=freight
                or not o.actual_logistics==o.actual_install==o.actual_packing==0
                or result['final']!=o.est_parts or result['final']<=o.actual_parts+o.actual_freight):
            return
        return _whole(o.actual_parts+o.actual_freight,'已核独立插座','实配件与独立快递逐项相符，排除整柜估价',o.actual_freight)
    try:
        wood, delivery = map(Decimal,cleared.groups())
    except ArithmeticError:
        return
    if (ov or o.actual_cost!=wood or o.actual_freight!=delivery or o.actual_install is not None or o.actual_packing is not None
            or not o.actual_cost or o.actual_cost<=0 or o.actual_parts!=0 or o.est_parts!=0
            or not o.actual_freight or o.actual_freight<=0 or o.actual_logistics!=o.actual_freight
            or factory[0].factory_bill_amount!=o.actual_cost or factory[0].payment_status!='paid'
            or not o.est_install or not o.est_packing or min(o.est_install,o.est_packing)<=0
            or o.theoretical_cost!=o.actual_cost+o.actual_freight
            or result['final']!=o.theoretical_cost+o.est_install+o.est_packing):
        return
    return dict(_whole(o.theoretical_cost,'整柜估价已核减','已核木作与快递，保留后续履约凭据检查',o.actual_freight),
                factory_wood=o.actual_cost,estimate_part=o.actual_freight)


def exclude_duplicate_estimates(db, o, result):
    """No purchase link. Only remove a proved duplicate, never an incurred amount."""
    reviewed = _reviewed_fragment(db, o, result)
    if reviewed is not None:
        return reviewed
    if (o.is_refill or o.status not in {"signed", "completed", "shipped", "paid"}
            or not o.order_date or not o.paid_amount or o.paid_amount < 0 or o.refund_amount
            or o.parts_override or result.get("parts_evidence") or result["final"] <= 0):
        return result
    if (result["cap_mode"] == "推演封顶85" and o.remark
            and ("本单无独立商品成本" in o.remark or "本单不重复计成本" in o.remark)):
        return _billed_topup(db, o, result)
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


def _billed_topup(db, order, result):
    """An empty cost column alone never transfers a charge to a different order."""
    from app.models.factory_recon_item import FactoryReconItem
    from app.models.order import FactoryOrder, PartPurchase
    from app.models.finance import PackingBill, LogisticsBill, WanshifuOrder
    from app.services.unified_finance_order_rules import detect_primary_order_transfer

    if (order.status not in ("signed", "completed") or order.qty != 1 or not order.ship_date
            or not order.tracking_no or not order.product_code or not order.platform
            or order.refund_status not in (None, "", "没有申请退款")
            or order.paid_amount <= 0 or order.install_ticket_no
            or any(v is not None for v in (order.actual_cost, order.actual_parts, order.actual_logistics,
                   order.actual_install, order.actual_packing, order.actual_freight, order.install_fee,
                   order.upstairs_fee, order.custom_surcharge))):
        return result
    no = order.order_no
    links = list(db.scalars(select(FactoryOrder).where(FactoryOrder.platform_order_no == no)))
    if len(links) != 1:
        return result
    link = links[0]
    ref = link.related_primary_order_no
    if (not ref or ref == no or link.voided_at or link.source_order_id != order.id
            or link.factory_cost_type != "same_order_topup" or link.factory_bill_amount != 0
            or not link.settlement_payment_id or link.payment_status != "paid"
            or not re.fullmatch(r"[0-9]{12,30}", ref)):
        return result
    note = order.remark.strip()
    if not re.fullmatch(
        rf"(?:追加补差价，本单无独立商品成本，成本计入主订单\s*{ref}|"
        rf"定制追加：[^，。]+，成本已含在主订单\s*{ref}的[0-9]+月工厂账单，本单不重复计成本。)", note
    ):
        return result
    facts = _fields(order, "remark seller_memo buyer_message")
    if (re.search(r"插座|另付|另计|单独计|独立费用|补运费|补安装", " ".join(str(v or "") for v in facts.values()))
            or detect_primary_order_transfer(facts, no, {ref: {}}) != ref):
        return result
    main = db.scalar(select(Order).where(Order.order_no == ref))
    if (not main or main.is_refill or main.platform != order.platform or main.product_code != order.product_code
            or main.status not in ("signed", "completed") or main.refund_amount
            or main.refund_status not in (None, "", "没有申请退款")
            or main.order_date != order.order_date or main.ship_date != order.ship_date
            or main.tracking_no != order.tracking_no or not main.paid_amount or main.paid_amount <= order.paid_amount
            or not main.actual_cost or main.actual_cost <= 0):
        return result
    mains = list(db.scalars(select(FactoryOrder).where(FactoryOrder.platform_order_no == ref)))
    if (len(mains) != 1 or mains[0].voided_at or mains[0].source_order_id != main.id
            or mains[0].factory_cost_type != "normal" or mains[0].payment_status != "paid"
            or mains[0].settlement_payment_id != link.settlement_payment_id
            or mains[0].factory_bill_amount != main.actual_cost):
        return result
    bills = list(db.scalars(select(FactoryReconItem).where(
        FactoryReconItem.order_no.in_((no, ref)) | FactoryReconItem.extra_order_no1.in_((no, ref))
        | FactoryReconItem.extra_order_no2.in_((no, ref)))))
    if len(bills) != 1:
        return result
    bill = bills[0]
    if (bill.order_no != ref or (bill.extra_order_no1, bill.extra_order_no2).count(no) != 1
            or bill.settle_price != main.actual_cost or bill.parent_item_id or bill.source != "import"
            or bill.resolution_kind or bill.resolved
            or db.scalar(select(FactoryReconItem.id).where(FactoryReconItem.parent_item_id == bill.id).limit(1))
            or not re.fullmatch(r"[a-fA-F0-9]{64}", bill.source_file_hash or "")):
        return result
    for table, condition in (
        (PackingBill, (PackingBill.order_no == no) | (PackingBill.matched_order_no == no)),
        (LogisticsBill, LogisticsBill.order_no == no),
        (WanshifuOrder, WanshifuOrder.matched_order_no == no),
        (PartPurchase, PartPurchase.related_order_no.contains(no)),
    ):
        if db.scalar(select(table.id).where(condition).limit(1)) is not None:
            return result
    from app.services.order_financials import _legacy_physical_cost_breakdown
    original = _legacy_physical_cost_breakdown(main, db, allow_regular_size=False)
    if original["factory_wood"] != main.actual_cost or original["final"] < main.actual_cost:
        return result
    return _whole(Decimal(0), "补差已含在主单", f"工厂账单 {bill.id} 已计入主订单 {ref}，本单仅保留收入、税和平台费")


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
