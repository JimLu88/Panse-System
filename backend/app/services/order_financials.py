# -*- coding: utf-8 -*-
"""统一财务口径: 会计总成本 + 利润 (用户拍板 2026-06-17)。全系统唯一来源, 不再各处各算。

会计总成本(每单) = 物理产品成本 + 物流 + 安装/上楼 + 售后 + 平台扣点 + 税费
  - 物理产品成本 = actual_cost(工厂实报, 含木作/打包/外采配件) 否则 theoretical_cost(推算)
  - 物流        = actual_freight
  - 安装/上楼   = install_fee + upstairs_fee
  - 售后        = 本单实际(有则用) 否则 全局均值(预测/缺失时, 用户拍板)
  - 平台扣点    = (实付 − 店铺实收) 若实收>0  否则  实付×(手续费率0.6% + 活动抽成率2%[按生效月])
  - 税费        = 本单 tax 有则用, 否则 实付×税率2%
利润 = 实付 − 退款 − 会计总成本

费率在「管理→财务系数设置」配 (改动 2次警告+密码)。settings key: fin_*。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from app.models.order import Order
from app.services import settings_service

# 默认费率 (用户拍板 2026-06-17)
DEFAULTS = {
    "fin_platform_handling_rate": "0.006",        # 平台手续费 0.6%
    "fin_platform_activity_rate": "0.02",         # 平台活动抽成 2% (如有)
    "fin_platform_activity_since": "2026-05-01",  # 活动抽成生效起始日 (5月起有, 1-4月无)
    "fin_platform_activity_until": "2026-06-30",  # 活动抽成截止日 (只 5-6 月有, 7 月起无, 用户拍板 2026-06-21)
    "fin_tax_rate": "0.02",                       # 税费 2%
    "fin_outsourcing_monthly": "10000",           # 人员外包预估 (无实际录入时, 5月起按此/月预估)
    "fin_outsourcing_est_since": "2026-05-01",    # 人员外包预估生效起始月
    "fin_refill_commission_rate": "0",            # 刷单(补单)佣金率 (占刷单流水, 默认0=没付佣金)
    "fin_wood_cost_ratio": "",                    # 木作占比(定制单非木作推算; 空=自动取定价表中位≈0.67), 用户 2026-06-25 选A
    # 定制成本v2 灰度开关 (用户 2026-06-29): 默认 "0"=关=旧口径完全不变。开="1": 方案A(有真实工厂账单的定制单
    # 不再兜底实付×85%)+方案4(非木作改用定价表配件 est_parts+物流+安装, 不再木作÷占比放大), 且**仅对
    # est_parts>0(定价表配件可信)的有账单定制单生效**; est_parts=0/空(配件不可信)仍走旧口径占比放大+兜底(分桶安全闸)。
    "fin_custom_cost_v2": "0",
    # 样块固定值口径 (用户拍板 2026-07-11): 样块成本读时现算, 完全不读账单/估算 → 数据污染免疫
    "fin_sample_wood_unit": "6",      # 样块木作 元/块
    "fin_sample_packing": "2",        # 样块打包 元/单
    "fin_sample_freight": "5",        # 样块快递 元/单
    "fin_sample_paid_divisor": "21",  # 块数 = round(实付÷此值); 实测 单块16.2-25 / 双块37-58.6
    "fin_sample_max_paid": "200",     # 护栏: 实付>此值不按样块计价 (防未来样块+家具混合单)
}
COEF_LABELS = {
    "fin_platform_handling_rate": "平台手续费率",
    "fin_platform_activity_rate": "平台活动抽成率",
    "fin_platform_activity_since": "平台活动抽成生效起始日",
    "fin_platform_activity_until": "平台活动抽成截止日",
    "fin_tax_rate": "税率",
    "fin_outsourcing_monthly": "人员外包预估(元/月)",
    "fin_outsourcing_est_since": "人员外包预估生效起始月",
    "fin_refill_commission_rate": "刷单佣金率(占刷单流水)",
    "fin_wood_cost_ratio": "木作占比(定制单非木作推算; 空=自动取定价表中位)",
    "fin_custom_cost_v2": "定制成本v2(方案A去兜底+方案4定价表配件; 默认关; 仅对配件可信的有账单定制单生效)",
    "fin_sample_wood_unit": "样块木作(元/块)",
    "fin_sample_packing": "样块打包(元/单)",
    "fin_sample_freight": "样块快递(元/单)",
    "fin_sample_paid_divisor": "样块块数推算除数(块数=round(实付÷此值))",
    "fin_sample_max_paid": "样块计价实付上限(超过不按样块算, 防混合单)",
}

# 售后费用字段 (订单总表内冗余列; 缺则用均值)
_AS_FIELDS = ("compensation_fee", "good_review_refund", "second_visit_fee",
              "return_pack_freight", "factory_compensation", "logistics_compensation")


def _d(v) -> Decimal:
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return Decimal("0")


# 木作占比 (用户 2026-06-25 选A): 定制单工厂账单只含木作, base-SKU 定价表非木作不准 →
# 改按 整件物理成本 ≈ 木作账单 ÷ 木作占比 推算(非木作随真实账单等比放大, 不靠定价表)。
# 占比默认取定价表中位(≈0.67), 可在财务系数(fin_wood_cost_ratio)调。
_WOOD_RATIO_DEFAULT = Decimal("0.67")
_WOOD_EST_MAX_MARGIN = Decimal("0.15")   # 定制单 floor (用户 2026-06-26 选A): 木作占比推算后毛利 > 此(即成本<实付×85%) → 兜底实付×85%, 让定制单成本恒≥实付×85%(净利≤~15%, 工厂木作账单只含木作不足信)。floor 只升不降: 账单高于此则保留真实推算
_CUSTOM_FLOOR_MIN_PAID = Decimal("1500")  # 定制 floor 下限: 实付<此 的小额单(仅追加插座/隔板/差价片段, 成本就该是那点) 不 floor
_wood_ratio_cache = {"v": _WOOD_RATIO_DEFAULT}
# 定制成本v2 灰度开关 模块缓存 (load_coefficients 刷新, 供 physical_cost_breakdown 无 coef 时读)。默认关。
_cost_v2_cache = {"on": False}


def custom_cost_v2_on() -> bool:
    """定制成本v2 是否开启 (模块缓存; load_coefficients 时按设置 fin_custom_cost_v2 刷新)。默认 False=旧口径。"""
    return _cost_v2_cache["on"]


def _pricing_wood_ratio_median(db: Session):
    """定价表 木作占比 = wood_cost / (physical_cost − packaging_cost) 中位数; 无数据返回 None。

    分母排除打包(2026-06-26): 让占比反推出的"整件物理"不含打包, 打包再由 physical_cost_breakdown
    单独 +packing 算一次, 否则定制单(木作÷占比已隐含打包)会与 packing 重复。
    """
    from app.models.pricing import PricingSku
    rs = []
    for w, p, pk in db.execute(select(
            PricingSku.wood_cost, PricingSku.physical_cost, PricingSku.packaging_cost)).all():
        denom = (float(p) - float(pk or 0)) if p is not None else 0.0
        if w and denom > 0:
            r = float(w) / denom
            if 0.1 <= r <= 1.0:
                rs.append(r)
    if not rs:
        return None
    rs.sort()
    return Decimal(str(round(rs[len(rs) // 2], 2)))


def wood_cost_ratio() -> Decimal:
    """当前木作占比 (模块缓存; load_coefficients 时按 设置→定价表中位→0.67 刷新)。"""
    return _wood_ratio_cache["v"]


def load_coefficients(db: Session) -> dict:
    """读财务系数 (没配用默认)。返回含解析好的 Decimal/date。"""
    raw = {k: (settings_service.get(db, k, env_fallback=False) or dv) for k, dv in DEFAULTS.items()}
    out = dict(raw)
    out["handling_rate"] = _d(raw["fin_platform_handling_rate"])
    out["activity_rate"] = _d(raw["fin_platform_activity_rate"])
    out["tax_rate"] = _d(raw["fin_tax_rate"])
    try:
        y, m, dd = (int(x) for x in str(raw["fin_platform_activity_since"]).split("-"))
        out["activity_since"] = date(y, m, dd)
    except Exception:  # noqa: BLE001
        out["activity_since"] = date(2026, 5, 1)
    try:
        y, m, dd = (int(x) for x in str(raw["fin_platform_activity_until"]).split("-"))
        out["activity_until"] = date(y, m, dd)
    except Exception:  # noqa: BLE001
        out["activity_until"] = date(2026, 6, 30)
    # 木作占比 (定制单非木作推算): 设置优先, 否则定价表中位, 兜底 0.67, clamp [0.3, 0.95]
    _wr = str(raw.get("fin_wood_cost_ratio") or "").strip()
    wr = _d(_wr) if _wr else (_pricing_wood_ratio_median(db) or _WOOD_RATIO_DEFAULT)
    if not (Decimal("0.3") <= wr <= Decimal("0.95")):
        wr = _WOOD_RATIO_DEFAULT
    out["wood_cost_ratio"] = wr
    _wood_ratio_cache["v"] = wr        # 刷新模块缓存, 供 physical_cost_breakdown(无 coef) 用
    # 定制成本v2 灰度开关刷新 (默认关; 任何非真值字符串都视为关)
    out["custom_cost_v2"] = str(raw.get("fin_custom_cost_v2") or "0").strip().lower() in ("1", "true", "on", "yes")
    _cost_v2_cache["on"] = out["custom_cost_v2"]
    # 样块固定值常数刷新 (模块缓存, 供 physical_cost_breakdown/cost_breakdown 无 db 调用点用);
    # 只接受正数, 空/垃圾保持内置默认 6/2/5/21/200
    for _ck, _sk in _SAMPLE_CFG_KEYS:
        _sv = str(raw.get(_sk) or "").strip()
        _nv = _d(_sv) if _sv else Decimal("0")
        if _nv > 0:
            _SAMPLE_CFG[_ck] = _nv
    from app.services.dated_coupon_cost import load_context
    out['dated_coupon_context'] = load_context(db)
    from app.services.consumer_experience_fee import load_service_fees
    out['service_fees'] = load_service_fees(db, out['dated_coupon_context'])
    return out


def order_aftersales(o: Order) -> Decimal:
    """本单实际售后费 (各冗余列之和)。"""
    return sum((_d(getattr(o, f, 0)) for f in _AS_FIELDS), Decimal("0"))


# 样块/小样单判定 (2026-07-11 用户裁定: 每个样块订单固定¥5小包运费)。关键词与
# order_cost_service.default_warehouse_for 的仓库判定同源; 实测全库仅命中
# "畔色木作木块小样…样品样块"家族(117单, 实付≤¥85), 无真产品误伤。
_SAMPLE_KEYWORDS = ("样块", "小样", "样品")


def is_sample_order(o: Order) -> bool:
    name = str(getattr(o, "product_name", "") or "")
    return any(k in name for k in _SAMPLE_KEYWORDS)


# 样块固定值常数 (用户拍板 2026-07-11), load_coefficients 按 fin_sample_* 设置刷新, 后台可调。
_SAMPLE_CFG = {"wood": Decimal("6"), "packing": Decimal("2"), "freight": Decimal("5"),
               "divisor": Decimal("21"), "max_paid": Decimal("200")}
_SAMPLE_CFG_KEYS = (("wood", "fin_sample_wood_unit"), ("packing", "fin_sample_packing"),
                    ("freight", "fin_sample_freight"), ("divisor", "fin_sample_paid_divisor"),
                    ("max_paid", "fin_sample_max_paid"))


def _sample_fixed_blocks(o: Order):
    """样块固定值口径命中判定: 命中返回块数(int), 否则 None。

    块数按实付推 round(实付÷21) —— Order.qty 对样块不可靠(买家拍多个木种是多行明细,
    合到订单行后件数丢失: 实测117单里14个实付37-85的双/三/四块单 qty=1)。实付区间实测
    单块16.2-25 / 双块32.4-58 / 三块58.6 / 四块84.8, 25↔32.4 之间有安全带。
    实付=0(取消未付)退回 qty(不进统计, 仅兜底)。实付>护栏(200)不命中: 防未来
    "样块+家具"混合单被整单按样块计价(家具单不可能≤200)。"""
    if not is_sample_order(o):
        return None
    paid = _d(getattr(o, "paid_amount", None))
    if paid > _SAMPLE_CFG["max_paid"]:
        return None
    if paid > 0:
        return max(1, int((paid / _SAMPLE_CFG["divisor"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    return max(1, int(getattr(o, "qty", None) or 1))


def aftersales_avg(db: Session) -> Decimal:
    """全局人均售后费 = 全部售后费 ÷ 订单数 (缺失/预测时填它, 用户拍板"算个总均值")。"""
    sums = db.execute(select(*[func.coalesce(func.sum(getattr(Order, f)), 0) for f in _AS_FIELDS])).one()
    total = sum((_d(x) for x in sums), Decimal("0"))
    cnt = db.execute(select(func.count(Order.id))).scalar() or 0
    return (total / cnt).quantize(Decimal("0.01")) if cnt else Decimal("0")


def returned_refund_clause():
    """Fully refunded products with confirmed physical return still incur expenses."""
    from sqlalchemy import and_, exists
    from app.models.marketing import AfterSales
    return and_(Order.paid_amount > 0, Order.refund_amount >= Order.paid_amount,
                Order.is_refill == False,
                exists(select(AfterSales.id).where(
                    AfterSales.platform_order_no == Order.order_no,
                    AfterSales.second_inbound_confirmed == "已确认")))


def accounting_order_clause():
    from sqlalchemy import or_
    from app.services.sales_analytics import settled_sale_clause
    return or_(settled_sale_clause(), returned_refund_clause())


def is_returned_refund(o: Order, db) -> bool:
    if db is None or _d(o.paid_amount) <= 0 or _d(o.refund_amount) < _d(o.paid_amount):
        return False
    return db.execute(select(Order.id).where(Order.id == o.id, returned_refund_clause())).first() is not None


def returned_expenses(o: Order) -> dict:
    # Recovered goods are not expensed again. Original outbound services are sunk costs.
    packing = _d(getattr(o, "actual_packing", None))
    freight = _d(o.actual_logistics if o.actual_logistics is not None else o.actual_freight)
    install = (_d(o.actual_install) if o.actual_install is not None
               else _d(o.install_fee) + _d(o.upstairs_fee))
    return {"packing": packing, "freight": freight, "install": install}


def _merged_cost(o, db, group):
    """The bill is for one production job, independently of Taobao link quantities."""
    from app.services.merged_factory_cost import estimate
    from app.services.verified_parts_cost import verified_rock_cost
    label = f"畔色{group.number}单，{len(group.children)}条链接合并计费一次"
    provisional = estimate(o)
    if provisional is not None:
        return {"factory_wood": Decimal("0"), "estimate_part": provisional,
                "packing": Decimal("0"), "precap_total": provisional, "final": provisional,
                "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                "merged_factory_no": group.number, "factory_bill_pending": True,
                "cap_mode": "合并定制暂估", "cap_label": label + "，按净实付的85%暂估，待工厂账单"}
    evidence = verified_rock_cost(db, o)
    wood = _d(o.actual_cost)
    parts = (evidence["amount"] if evidence is not None else
             _d(o.est_parts) if _d(o.est_parts) > 0 else _d(o.actual_parts))
    packing = _d(o.actual_packing if o.actual_packing is not None else o.est_packing)
    freight = _d(o.actual_logistics if o.actual_logistics is not None else
                 o.actual_freight if o.actual_freight is not None else o.est_logistics)
    install = (_d(o.actual_install) if o.actual_install is not None else
               _d(o.install_fee) + _d(o.upstairs_fee) if o.install_fee is not None or
               o.upstairs_fee is not None else _d(o.est_install))
    total = wood + parts + packing + freight + install
    pending = wood <= 0
    return {"factory_wood": wood, "estimate_part": parts + freight + install,
            "packing": packing, "precap_total": total, "final": total,
            "logistics_component": freight, "install_component": install,
            "parts_evidence": evidence, "merged_factory_no": group.number,
            "factory_bill_pending": pending, "cap_mode": "合并定制待核" if pending else "合并定制实账",
            "cap_label": label + ("，缺工厂账单，仅列已知分项" if pending else "，工厂账单已归主单")}


def _legacy_physical_cost_breakdown(o: Order, db=None, *, allow_regular_size=True) -> dict:
    """物理产品成本(商品成本)的加法拆解 + 封顶 —— 供逐单核对导出逐项公式回推。physical_cost() 复用本函数。

    返回:
      factory_wood   工厂账单木作(actual_cost; 无账单=0)
      estimate_part  定价表估算(配件+物流+安装; 含物流/安装实际调整。推演单=定价表物理整件)
      packing        打包(实际优先否则预估)
      precap_total   = factory_wood + estimate_part + packing (封顶前)
      cap_mode       封顶模式: none / 缺配件85 / 推演封顶85 / 片段85
      cap_label      封顶说明
      final          最终物理成本(封顶后); 触发封顶时 = 实付×0.85

    口径同历史(2026-06-20/25): 工厂账单只含木作→非木作按定价表补; 定制单缺配件→至少实付×85%;
    推演成本>实付→实付×85%; 定金/分期/差价片段(实付<成本×50%)→实付×85%。
    """
    # All callers of an attached order use the same evidence-aware calculation.
    explicit_db = db is not None
    if db is None and isinstance(o, Order):
        db = object_session(o)
    if is_returned_refund(o, db):
        packing = returned_expenses(o)["packing"]
        return {"factory_wood": Decimal("0"), "estimate_part": Decimal("0"),
                "packing": packing, "precap_total": packing, "final": packing,
                "cap_mode": "退货已入库", "cap_label": "退回商品不重复计损；原打包、物流、安装及售后分别计费",
                "logistics_component": Decimal("0"), "install_component": Decimal("0")}
    from app.services import sku_utils
    # A confirmed accessory charge on a mixed top-up remains on this order;
    # only the furniture/customization portion belongs to the primary order.
    override = getattr(o, "parts_override", None) or {}
    if override.get("confirmed_socket_qty") and override.get("primary_order_no") and not o.is_refill:
        qty = _d(override.get("confirmed_socket_qty"))
        unit = _d(override.get("confirmed_socket_unit_cost"))
        total = _d(override.get("confirmed_socket_total"))
        freight = _d(override.get("confirmed_socket_freight"))
        if qty > 0 and qty == qty.to_integral_value() and unit > 0 and total == qty * unit and freight >= 0:
            cost = total + freight
            return {"factory_wood": Decimal("0"), "estimate_part": cost,
                    "packing": Decimal("0"), "precap_total": cost, "final": cost,
                    "logistics_component": freight, "install_component": Decimal("0"),
                    "cap_mode": "确认混合补差插座", "cap_label": f"插座{qty}个×{unit}元+运费{freight}元；定制补差成本归主单"}
    nz = lambda a, e: _d(a) if a is not None else _d(e)   # 实际优先, 否则预估
    # 封顶/兜底基数 = 真实收入(实付−退款) (用户 2026-07-14: 一单两件退一件, 兜底85曾按毛实付
    # 把退掉那件的成本也背上, 全库实扫8单)。检测类判断(插座100倍数/片段实配件门)仍用毛实付。
    paid = _d(o.paid_amount) - _d(getattr(o, "refund_amount", None))
    if paid < 0:
        paid = Decimal("0")
    _is_custom = bool(getattr(o, "is_custom", False)) or sku_utils.is_custom_sku_code(
        getattr(o, "sku_code", None), getattr(o, "product_code", None))

    from app.services.merged_factory_cost import cost_group
    group = cost_group(db, o)
    if group:
        return _merged_cost(o, db, group)

    # 插座追加固定价 (用户拍板 2026-07-14): 不限产品名, 备注纯插座(混大件自动排除) 且
    # 毛实付为 100 的倍数(插座零售 100/个) → 成本 = 55×数量 + 运费8, 账单一概不吃
    # (实测 …92909 ¥100 插座单吃了错配的物流567/打包480 → 成本1122)。
    # 数量: 备注显式写了用备注; 没写按 毛实付/100 推。非100倍数/混大件 → 走原路径(专链插座等)。
    if not bool(getattr(o, "is_refill", False)):
        from app.services.custom_order_reconcile_service import (
            is_pure_socket_addon as _sock_chk, remark_text as _sock_rt,
            socket_qty_explicit as _sock_qty)
        _gp = _d(o.paid_amount)
        _stxt = _sock_rt(o)
        if _gp > 0 and _gp % Decimal("100") == 0 and _sock_chk(_stxt):
            _q = _sock_qty(_stxt) or int(_gp / Decimal("100")) or 1
            _sock_cost = (Decimal("55") * _q + Decimal("8")).quantize(Decimal("0.01"))
            return {"factory_wood": Decimal("0"), "estimate_part": _sock_cost,
                    "packing": Decimal("0"), "precap_total": _sock_cost,
                    "cap_mode": "插座追加固定",
                    "logistics_component": Decimal("8"), "install_component": Decimal("0"),
                    "cap_label": f"备注纯插座+实付100倍数 → 55×{_q}个+运费8, 不吃账单/估值",
                    "final": _sock_cost}
    _al, _el = getattr(o, "actual_logistics", None), getattr(o, "est_logistics", None)
    _ai, _ei = getattr(o, "actual_install", None), getattr(o, "est_install", None)
    packing = nz(getattr(o, "actual_packing", None), getattr(o, "est_packing", None))
    # 嵌入 theoretical 的预估打包(定价表 physical_cost 含 packaging, theoretical=physical×件数 故含打包)。
    # 凡 estimate_part 从 theoretical 派生的分支, 先减掉它, 再由上面 packing 项统一算一次(防与打包重复, 2026-06-26 修)。
    est_pack = _d(getattr(o, "est_packing", None))
    cap_mode, cap_label = "none", ""

    # 人工确认的纯增加材料费用虽通过差价/补拍链接收款，仍有本单材料成本。
    # 只接受明确的 80% 备注且无工厂实账；平台扣点和税继续在 cost_breakdown 单列。
    _material_note = (getattr(o, "remark", None) or "") + " " + (getattr(o, "seller_memo", None) or "")
    if ("纯增加材料费用" in _material_note and "80%" in _material_note
            and not bool(getattr(o, "is_refill", False)) and _d(o.actual_cost) <= 0):
        _material_cost = (paid * Decimal("0.80")).quantize(Decimal("0.01"))
        return {"factory_wood": Decimal("0"), "estimate_part": _material_cost,
                "packing": Decimal("0"), "precap_total": _material_cost,
                "cap_mode": "纯增加材料80", "logistics_component": Decimal("0"),
                "install_component": Decimal("0"),
                "cap_label": "人工确认纯增加材料费用→本单实付扣退款后按80%计材料成本",
                "final": _material_cost}

    # 人工确认的混合补差价单：只新增一个 Xpower 插座，其他定制成本已归主单。
    # 其收款不一定是纯插座零售价 100 的倍数，不能被下方“追加归主单”清零；
    # 历史 actual_cost=55 是插座而非木作，故不按工厂木作重复入账。
    _socket_note = (getattr(o, "remark", None) or "")
    if ("仅追加1个插座" in _socket_note and "插座成本55元" in _socket_note
            and "快递8元" in _socket_note and not bool(getattr(o, "is_refill", False))):
        _socket_cost = Decimal("55")
        _socket_freight = Decimal("8")
        return {"factory_wood": Decimal("0"), "estimate_part": _socket_cost + _socket_freight,
                "packing": Decimal("0"), "precap_total": _socket_cost + _socket_freight,
                "cap_mode": "确认插座补差价", "logistics_component": _socket_freight,
                "install_component": Decimal("0"),
                "cap_label": "人工确认本单仅插座55元与独立快递8元；其余定制成本归主单",
                "final": _socket_cost + _socket_freight}

    # A recorded explicit material-cost decision takes precedence over generic
    # addon/whole-furniture estimates. Buyer messages cannot set accounting cost.
    import re
    _manual_material = re.search(r'纯材料费用.*?成本设置为\s*(\d+(?:\.\d+)?)', _material_note)
    if (_manual_material and o.actual_cost is None and not o.is_refill
            and o.theoretical_cost is not None
            and _d(o.theoretical_cost) == _d(_manual_material.group(1))):
        value = _d(o.theoretical_cost)
        return {'factory_wood': Decimal(0), 'estimate_part': value, 'packing': Decimal(0),
                'precap_total': value, 'final': value, 'cap_mode': '人工确认材料成本',
                'cap_label': '商家成本备注与已保存理论成本一致；不追加整件打包物流估值',
                'logistics_component': Decimal(0), 'install_component': Decimal(0)}

    # 非产品单(官方服务/专链/邮费/补拍/安装/送货)整单成本归零 (用户 2026-06-26; 复用系统权威检测器
    # zero_cost_reason — 不含样块/样品[另按实际¥13], 不含差价[走片段规则])。否则残留 配件/物流 估值。
    # 例外 — 专链/补拍单里「备注追加插座」的(2026-07-02 修, 用户拍板): 定制单常年用「差价邮费补拍专链」
    # 这类通用链接收补发配件的钱(如"两个T25插座"), 该按插座真实成本算(theoretical_cost 已由
    # custom_order_reconcile 的插座规则推演=AC-1007×数量+运费), 且【不叠加】大件物流/打包/安装 ——
    # 这类补发小件的单常残留大件 est_packing/est_logistics/est_install 脏值(定价表其实为空), 叠上去会虚高。
    # 只认「纯插座追加」(is_pure_socket_addon: 含插座且非大件); 其余专链/补拍/差价单仍整单归零(不走插座成本)。
    from app.services.order_cost_service import zero_cost_reason
    if not bool(getattr(o, "is_refill", False)) and zero_cost_reason(o):
        # 有真实工厂账单的"专链/差价/补拍"单 = 通过通用链接收款的真生产单, 不归零 (2026-07-10,
        # 实测 …95421412 差价专链收¥2680、工厂账单¥1280 被归零 → 成本0、利润虚高95%)。实证优先:
        # 按实际入账 = 工厂账单 + 实际配件/物流/安装/打包(只取 actual_*, 不带 est —— 归零规则本就是
        # 防这类单残留大件估值脏值, 本例外分支保持同样洁癖)。
        if _d(o.actual_cost) > 0:
            _fw = _d(o.actual_cost)
            _ep = (_d(getattr(o, "actual_parts", None)) + _d(getattr(o, "actual_logistics", None))
                   + _d(getattr(o, "actual_install", None)))
            _pk = _d(getattr(o, "actual_packing", None))
            _tot = _fw + _ep + _pk
            return {"factory_wood": _fw, "estimate_part": _ep, "packing": _pk,
                    "precap_total": _tot, "cap_mode": "专链实账",
                    "cap_label": "专链/差价/补拍但有工厂账单→真生产单, 按实际入账(不带估算脏值)",
                    "logistics_component": _d(getattr(o, "actual_logistics", None)),
                    "install_component": _d(getattr(o, "actual_install", None)),
                    "final": _tot}
        from app.services.custom_order_reconcile_service import is_pure_socket_addon, remark_text
        if _is_custom and o.theoretical_cost is not None and is_pure_socket_addon(remark_text(o)):
            tc = _d(o.theoretical_cost)
            return {"factory_wood": Decimal("0"), "estimate_part": tc, "packing": Decimal("0"),
                    "precap_total": tc, "cap_mode": "专链插座追加",
                    "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                    "cap_label": "专链/补拍+备注插座→只算插座推演(含运费), 不叠加大件物流/打包/安装",
                    "final": tc}
        return {"factory_wood": Decimal("0"), "estimate_part": Decimal("0"), "packing": Decimal("0"),
                "precap_total": Decimal("0"), "cap_mode": "非产品归零",
                "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                "cap_label": "官方服务/专链/邮费/补拍 非产品 → 成本0", "final": Decimal("0")}

    # 明确的小配件另行成交单不归主单：本单收款按 85% 计成本，不能因为备注
    # 含「追加」而被下面的定制追加规则清零。保留平台费、税在 cost_breakdown 单列。
    _small_addon_note = (getattr(o, "remark", None) or "")
    if ("追加小配件" in _small_addon_note and "85%" in _small_addon_note
            and not bool(getattr(o, "is_refill", False))):
        _small_cost = (paid * Decimal("0.85")).quantize(Decimal("0.01"))
        return {"factory_wood": Decimal("0"), "estimate_part": _small_cost,
                "packing": Decimal("0"), "precap_total": _small_cost,
                "cap_mode": "追加小配件85", "logistics_component": Decimal("0"),
                "install_component": Decimal("0"),
                "cap_label": "人工确认追加小配件→本单实付扣退款后按85%计成本",
                "final": _small_cost}

    # 定制追加归主单 (用户拍板 2026-07-14): 备注含「追加」定制语义(纯插座追加除外, 那走插座成本)
    # + 同客户另有更大的主订单 → 本单是定制补拍链接, 成本随主单工厂账单走, 本单归零。
    # 案例 …35486210「追加上柜定制」¥2480: 主单 …43486210 账单¥7600 已含上柜, 本单曾被配件阶梯
    # 算出 ¥1871 假成本。需 db(查主单), db=None 的调用点保持旧口径。
    if db is not None and not bool(getattr(o, "is_refill", False)):
        from app.services.custom_order_reconcile_service import is_pure_socket_addon as _ipsa
        from app.services.custom_order_reconcile_service import remark_text as _rt
        _addon_txt = _rt(o)
        if "追加" in _addon_txt and not _ipsa(_addon_txt) and _has_bigger_main_order(db, o):
            return {"factory_wood": Decimal("0"), "estimate_part": Decimal("0"),
                    "packing": Decimal("0"), "precap_total": Decimal("0"),
                    "cap_mode": "定制追加归主单",
                    "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                    "cap_label": "备注定制追加(非插座)+同客户有主订单 → 成本记在主单工厂账单, 本单归零",
                    "final": Decimal("0")}

    # 样块单固定值 (用户拍板 2026-07-11, 取代同日"实报优先"版): 商品成本 = 木作6/块×块数 + 打包2/单,
    # 运费5/单由 cost_breakdown 单列(物流列); 常数存财务系数(fin_sample_*)后台可调。
    # 读时现算、完全不读 actual_/est_/theoretical —— 历史七种花数(0/1/5/6/8/13/14)的病灶
    # (账单把双块记6 / 核对表合并把物流写0 / est 塞大件脏值300/170 / theo 一会13一会19一会26)
    # 全部失效, 未来导入/账单/夜间重算再怎么写字段都污染不到。块数推法与混合单护栏见 _sample_fixed_blocks。
    _blocks = _sample_fixed_blocks(o)
    if _blocks is not None:
        _fw = _SAMPLE_CFG["wood"] * _blocks
        _pk = _SAMPLE_CFG["packing"]
        _tot = _fw + _pk
        return {"factory_wood": _fw, "estimate_part": Decimal("0"), "packing": _pk,
                "precap_total": _tot, "cap_mode": "样块固定",
                "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                "cap_label": (f"样块固定值: 木作{_SAMPLE_CFG['wood']}/块×{_blocks}块 + "
                              f"打包{_SAMPLE_CFG['packing']}/单; 运费{_SAMPLE_CFG['freight']}/单走物流列"),
                "final": _tot}

    # 逐单真实配件 (用户 2026-06-26): actual_parts 非空 → 改逐项计价(木作+物流+安装+打包+配件),
    # 跳过占比估算与实付×85% floor。物流/安装/打包各分项 actual 优先否则 est; 木作取工厂账单否则定价木作估。
    # 配件项改按预估优先 (用户 2026-07-13: "¥352 这种多出来的费用搞不清楚就按配件预估走" ——
    # 归集来的 actual_parts 来源难核, 定价表 est_parts 更可信; est_parts 没配(≤0)才退回归集值)。
    _aparts = getattr(o, "actual_parts", None)
    from app.services.verified_parts_cost import verified_rock_cost
    _verified_parts = verified_rock_cost(db, o)
    if _verified_parts is not None and _aparts is None:
        _aparts = _verified_parts['amount']
    _wce_frag = _d(getattr(o, "wood_cost_est", None))
    if (_aparts is not None and o.actual_cost is None
            and _wce_frag > 0 and _d(o.paid_amount) < _wce_frag):
        # 无工厂账单 + 有实配件 + 实付连整件木作估都不到(=不可能是整件成交, 是差价/补拍片段;
        # 用户 2026-07-14: 6月10单实付几百被算成整件几千): 本分支原"木作取账单否则木作估"
        # 让片段挂上整件 wood_cost_est(5100) 和整件配件阶梯(1871), 又提前 return 绕过片段封顶
        # → 成本虚爆。片段只算实际: 实配件 + 实际打包/物流/安装, 不带任何整件估值。
        # 实付≥木作估的大额真实单(如 …3049 实付12235>木作估5200, 等账单)不进此门, 仍整件逐项。
        _ep0 = _d(_aparts) + _d(_al) + _d(_ai)
        _pk0 = _d(getattr(o, "actual_packing", None))
        _tot0 = _ep0 + _pk0
        return {"factory_wood": Decimal("0"), "estimate_part": _ep0, "packing": _pk0,
                "precap_total": _tot0, "cap_mode": "片段实配件",
                "logistics_component": _d(_al), "install_component": _d(_ai),
                "cap_label": "无工厂账单+有实配件→只算实际(实配件+实际打包/物流/安装), 不带整件估值",
                "final": _tot0}
    if _aparts is not None:
        factory_wood = nz(o.actual_cost, getattr(o, "wood_cost_est", None))
        _pp = _d(getattr(o, "est_parts", None))
        _parts_term = (_verified_parts['amount'] if _verified_parts is not None
                       else _pp if _pp > 0 else _d(_aparts))
        estimate_part = nz(_al, _el) + nz(_ai, _ei) + _parts_term   # 物流 + 安装 + 配件(预估优先)
        precap = factory_wood + estimate_part + packing
        cost = precap if precap > 0 else Decimal("0")
        return {
            "factory_wood": factory_wood, "estimate_part": estimate_part, "packing": packing,
            "precap_total": precap, "cap_mode": "实配件分项",
            "logistics_component": nz(_al, _el), "install_component": nz(_ai, _ei),
            "cap_label": ("逐项计价(木作+物流+安装+打包+配件[定价表预估优先"
                          + ("" if _pp > 0 else "; 无预估→归集值") + "]), 不占比不封顶"),
            "final": cost,
            "parts_evidence": _verified_parts,
        }

    # 物流/安装分量跟踪 (2026-07-12 用户: 逐单核对表拆列显示) —— 记录 final 里"可拆出"的
    # 物流/安装金额, 供报表 商品成本−分量、物流/安装列+分量 展示, 合计恒等。
    # 不可拆的分支恒 0: 定制占比放大(物流隐含在比例里)/套常规款/插座推演/封顶兜底(=实付×85%)。
    _logi_comp = _inst_comp = Decimal("0")
    if o.actual_cost is not None:
        factory_wood = _d(o.actual_cost)   # 工厂账单 = 木作
        if _is_custom:
            _ep = _d(getattr(o, "est_parts", None))
            if custom_cost_v2_on() and _ep > 0:
                # 定制成本v2 灰度(用户 2026-06-29, 默认关; 仅 est_parts>0 配件可信 才进):
                #   方案4: 非木作 = 定价表配件(est_parts) + 物流 + 安装 (不再木作÷占比放大);
                #   方案A: 设 cap_mode='v2实配件' → 下方"定制兜底85"因 cap_mode!='none' 自动跳过(不再兜底)。
                estimate_part = _ep + nz(_al, _el) + nz(_ai, _ei)
                _logi_comp, _inst_comp = nz(_al, _el), nz(_ai, _ei)
                precap = factory_wood + estimate_part + packing
                cost = precap
                cap_mode, cap_label = "v2实配件", "定制v2: 非木作=定价表配件+物流+安装(不÷占比); 有账单不兜底"
            else:
                # 旧口径 / 配件不可信(est_parts=0)分桶回退(用户 2026-06-25 选A): base-SKU 定价表非木作不准
                # → 非木作 = 木作账单×(1/占比−1) 推算, 整件物理 ≈ 木作账单 ÷ 木作占比, 下方仍兜底实付×85%。
                ratio = wood_cost_ratio()
                estimate_part = (factory_wood * (Decimal("1") / ratio - Decimal("1"))
                                 if (ratio > 0 and factory_wood > 0) else Decimal("0"))
                precap = factory_wood + estimate_part + packing
                cost = precap
        else:
            # 非定制单 (用户 2026-07-14 "按阶梯改余数法"): 配件不再用 理论−木作−打包 的余数 —
            # 定价与实际脱节时(理论900的SKU工厂账单5000)余数被挤成负配件, 全库实扫 11 单。
            # 改直读配件阶梯 est_parts(SKU行外配件直用/空则按木作账单挑最近规格行,
            # order_cost_service._pricing_parts_for 写入, 天然≥0); 无阶梯值(无定价参照)→配件0,
            # 物流/安装照旧 actual 优先否则 est。结构与定制v2实配件对齐, 分量天然可拆。
            _ep2 = getattr(o, "est_parts", None)
            estimate_part = (_d(_ep2) if _ep2 is not None else Decimal("0")) \
                + nz(_al, _el) + nz(_ai, _ei)
            _logi_comp, _inst_comp = nz(_al, _el), nz(_ai, _ei)
            precap = factory_wood + estimate_part + packing
            cost = precap
    else:
        # 套常规同尺寸款 (第二阶段, 用户拍板 2026-07-02): db 提供 + 定制单 + 过全部护栏 → 直接用常规款
        # physical(完整物理成本), 不叠 est_ 也不 floor。护栏(多商品/片段/缺尺寸/超大)在 regular_size_cost
        # 内部判, 不命中(cost=None)则落下面原逻辑(theoretical+est+floor)。db=None(其余调用点)保持旧口径不变。
        if db is not None and explicit_db and allow_regular_size and _is_custom:
            from app.services.order_cost_service import regular_size_cost
            _rc, _kind = regular_size_cost(db, o)
            if _rc is not None:
                return {"factory_wood": Decimal("0"), "estimate_part": _rc, "packing": Decimal("0"),
                        "precap_total": _rc, "cap_mode": "套常规同尺寸款",
                        "logistics_component": Decimal("0"), "install_component": Decimal("0"),
                        "cap_label": "定制尺寸→常规款physical(%s)" % _kind, "final": _rc}
        factory_wood = Decimal("0")
        estimate_part = _d(o.theoretical_cost)   # 定价表物理(含物流/安装/打包预估)
        if not _is_custom:
            estimate_part -= est_pack   # 非定制 theoretical=定价表physical(含打包)→减嵌入打包; 定制 theoretical 来自定制报价/兜底(不含打包)不减
        if _al is not None and _el is not None:
            estimate_part += _d(_al) - _d(_el)
        if _ai is not None and _ei is not None:
            estimate_part += _d(_ai) - _d(_ei)
        if not _is_custom:   # 非定制 theo=定价表物理, 物流/安装分量可拆; 定制 theo 来自定制报价不可拆
            _logi_comp = _d(_al) if (_al is not None and _el is not None) else (_d(_el) if _el is not None else Decimal("0"))
            _inst_comp = _d(_ai) if (_ai is not None and _ei is not None) else (_d(_ei) if _ei is not None else Decimal("0"))
        precap = factory_wood + estimate_part + packing
        cost = precap
        # 推演单(无工厂账单): 推演成本 > 实付 → 实付×85%封顶(追加/差价/凑单片段, 用户 2026-06-25 选A)
        if paid > 0 and cost > paid:
            cost = (paid * Decimal("0.85")).quantize(Decimal("0.01"))
            cap_mode, cap_label = "推演封顶85", "推演成本>实付→实付×85%封顶"
    # 定制单 floor (用户 2026-06-26 选A): 不论有无工厂账单, 定制单成本恒兜底至 实付×85%
    # (= max(木作推算/定制报价, 实付×85%); 工厂木作账单只含木作、定制报价也常偏低 → 至少留~15%毛利)。
    # 仅排除小额追加/差价片段(实付<_CUSTOM_FLOOR_MIN_PAID, 成本就该是那点); cap_mode 仍 none 才 floor
    # (推演封顶85 已把超实付的压到实付×85%, 不重复)。
    if (_is_custom and cap_mode == "none" and paid >= _CUSTOM_FLOOR_MIN_PAID
            and cost < paid * (Decimal("1") - _WOOD_EST_MAX_MARGIN)):
        cost = (paid * Decimal("0.85")).quantize(Decimal("0.01"))
        cap_mode, cap_label = "定制兜底85", "定制单成本兜底至实付×85%(工厂木作账单/定制报价不足信)"
    if cost < 0:
        cost = Decimal("0")
        if cap_mode == "none":   # 加法分量算出负数(罕见, 物流/安装实际远小于预估)→ 归零, 标记便于导出按实值显示
            cap_mode, cap_label = "归零", "成本分量计算为负→归零"
    # 片段封顶(定金/分期/差价: 实付 < 成本×50% → 不背整份成本)
    if cost > 0 and paid > 0 and paid < cost * Decimal("0.5"):
        cost = (paid * Decimal("0.85")).quantize(Decimal("0.01"))
        cap_mode, cap_label = "片段85", "片段(实付<成本×50%)→实付×85%封顶"
    # 封顶/兜底/归零单: 商品成本=实付×85%等整体值, 分量不可拆(防拆出负商品成本)。
    # 豁免 v2实配件 (用户 2026-07-13: 定制单有物流/安装账单也不例外, 要在逐单核对拆列显示+弹窗计入):
    # 它是纯加法分支(木作+定价配件+物流+安装+打包), 分量天然可拆; 曾被本清零误伤 → 1月定制单
    # 实报734/280明明在账却列显0、钱埋进"配件及其他"。若后续被片段85改写 cap_mode 则仍清零(不可拆)。
    if cap_mode not in ("none", "v2实配件"):
        _logi_comp = _inst_comp = Decimal("0")
    return {
        "factory_wood": factory_wood, "estimate_part": estimate_part, "packing": packing,
        "precap_total": precap, "cap_mode": cap_mode, "cap_label": cap_label, "final": cost,
        "logistics_component": _logi_comp, "install_component": _inst_comp,
    }


def _has_bigger_main_order(db, o: Order) -> bool:
    """同客户(电话优先, 否则姓名)是否另有一张实付更大的正式成交单 —— 有 = 本单是追加/补拍片段。
    (定制追加归主单 判据的一半; 另一半是备注含「追加」, 见 physical_cost_breakdown。)"""
    from sqlalchemy import select as _sel
    phone = (getattr(o, "customer_phone", None) or "").strip()
    name = (getattr(o, "customer_name", None) or "").strip()
    if not phone and not name:
        return False
    cond = (Order.customer_phone == phone) if phone else (Order.customer_name == name)
    row = db.execute(
        _sel(Order.id).where(
            cond,
            Order.order_no != o.order_no,
            Order.status.in_(("paid", "shipped", "signed", "aftersales")),
            Order.is_refill == False,  # noqa: E712
            Order.paid_amount > (o.paid_amount or Decimal("0")),
        ).limit(1)
    ).first()
    return row is not None


def physical_cost_breakdown(o: Order, db=None, *, allow_regular_size=True) -> dict:
    result = _legacy_physical_cost_breakdown(o, db, allow_regular_size=allow_regular_size)
    session = db if db is not None else object_session(o) if isinstance(o, Order) else None
    if session is None or not getattr(o, 'id', None):
        return result
    if isinstance(o, Order) and result.get("final") == 0 and result.get("cap_mode") in ("none", "非产品归零"):
        from app.services.legacy_order_evidence import missing_import_cost
        result = missing_import_cost(session, o, result) or result
    from app.services.purchase_cost_link_service import has_active_link
    if not has_active_link(session, o.id):
        if isinstance(o, Order):
            from app.services.legacy_order_evidence import exclude_duplicate_estimates
            return exclude_duplicate_estimates(session, o, result)
        return result
    from app.services.purchase_cost_link_service import order_cost_evidence
    evidence = order_cost_evidence(session, o)
    result['purchase_cost_evidence'] = evidence
    from app.services.sku_utils import is_custom_sku_code
    eligible = (result.get('cap_mode') in ('none', '实配件分项')
                and not o.is_custom and not o.is_refill and not is_custom_sku_code(o.sku_code, o.product_code)
                and not _d(o.refund_amount) and o.status not in ('cancelled', 'pending_payment')
                and not getattr(o, 'parts_override', None))
    entries = [e for e in evidence['entries'] if e['status'] == 'verified']
    # Keep the pre-existing verified rock replacement; never apply it a second time.
    if result.get('parts_evidence'):
        entries = [e for e in entries if e['component'] != 'rock_slab']
    if not eligible:
        evidence['application'] = '待核：当前订单按特殊成本规则计算，保留原口径'
        return result
    delta = sum((_d(e['allocated_amount'])-_d(e['replaced_estimate']) for e in entries), Decimal(0))
    if _d(result['estimate_part']) + delta < 0 or _d(result['final']) + delta < 0:
        evidence['application'] = '待核：替换金额超过当前可拆成本'
        return result
    result['estimate_part'] += delta
    result['precap_total'] += delta
    result['final'] += delta
    evidence['applied_delta'] = str(delta)
    evidence['applied_link_keys'] = [e['link_key'] for e in entries]
    if entries:
        result['cap_label'] += '；已核实采购替换对应估算（其余仍按原口径）'
    return result


def physical_cost(o: Order, db=None, *, allow_regular_size=True) -> Decimal:
    """物理产品成本 = 工厂实报成本优先, 否则系统推算 (含木作/打包/外采配件)。

    实现委托 physical_cost_breakdown(o)["final"](单一真源, 同时供导出逐项公式回推)。口径:
    非木作补回(工厂账单只含木作→按定价表补配件/物流/安装) / 定制单缺配件→实付×85% /
    推演成本>实付→实付×85% / 定金片段(实付<成本×50%)→实付×85%。详见 physical_cost_breakdown。
    db 传入: 定制单套常规同尺寸款(第二阶段); db=None 保持旧口径(其余调用点不受影响)。"""
    return physical_cost_breakdown(o, db, allow_regular_size=allow_regular_size)["final"]


def platform_deduction(o: Order, coef: dict) -> Decimal:
    base = _base_platform_deduction(o, coef)
    entry = coef.get('service_fees', {}).get('orders', {}).get(getattr(o, 'order_no', None))
    if not entry:
        return base
    fee, basic = entry
    # A verified gross/net gap may already contain this charge. An estimate
    # coincidentally equal to the same amount is not evidence of inclusion.
    if basic is not None and basic >= 0 and base == basic + fee:
        context = coef.get('dated_coupon_context')
        from app.services.dated_coupon_cost import window_for
        if not (context and window_for(o, context)):
            paid, recv = _d(o.paid_amount), _d(o.shop_received_amount)
            state = o.platform_field_state or {}
            refund = 0 if state.get('shop_received_basis') == 'before_refund' else _d(o.refund_amount)
            if recv > 0 and paid - recv - refund == base and base <= paid * Decimal('0.08'):
                return base
    return base + fee


def _base_platform_deduction(o: Order, coef: dict) -> Decimal:
    """平台扣点: 有店铺实收→实付−实收(真实); 否则 实付×(手续费率+活动抽成率[按生效月])。

    护栏(2026-06-20): 分期购/部分到账单 实收 远小于 实付, 直接取 实付−实收 会把"未到账分期款"
    误当平台费(实测 5117408713503179541 分期被算成实付58%的扣点, 单笔虚增费用¥3698)。
    故 实付−实收 超过合理扣点上限(实付×8%, 正常平台扣点仅2-4%)时, 判为部分到账, 改用率算法。"""
    if coef.get('dated_coupon_context'):
        from app.services.dated_coupon_cost import breakdown, window_for
        if window_for(o, coef['dated_coupon_context']):
            return breakdown(o, coef, coef['dated_coupon_context'])['total']
    state = getattr(o, "platform_field_state", None) or {}
    if state.get("platform_fee_basis") == "confirmed_amount" and o.platform_fee is not None:
        return _d(o.platform_fee)
    paid = _d(o.paid_amount)
    recv = _d(o.shop_received_amount)
    rate = coef["handling_rate"]
    # 活动抽成只在 [生效日, 截止日] 区间内加 (用户拍板 2026-06-21: 只 5-6 月有活动, 4月前/7月后都没有)。
    # activity_until 缺省(老式手搓 coef)→ 退回只有下界的旧行为, 防 KeyError。
    _until = coef.get("activity_until")
    if (o.order_date and o.order_date >= coef["activity_since"]
            and (_until is None or o.order_date <= _until)):
        rate += coef["activity_rate"]
    if recv > 0 and recv < paid:
        # recv 视为退款后净额→扣退款只留纯平台费(防退款双扣: 收入侧已减过退款)。
        # 钳制(2026-06-26): 退款最多扣到 实付−实收, 防个别单 recv 非退款后净额(毛额)时把退款多扣→平台费虚低/转负落率算法。
        _gap = paid - recv
        state = getattr(o, "platform_field_state", None) or {}
        refund_in_receipt = (Decimal("0") if state.get("shop_received_basis") == "before_refund"
                             else _d(getattr(o, "refund_amount", 0)))
        diff = _gap - min(refund_in_receipt, _gap)
        if Decimal("0") <= diff <= paid * Decimal("0.08"):
            return diff
        # diff 远超合理扣点 → 分期/部分到账, 落到下面率算法, 不把未到账款当平台费
    return (paid * rate).quantize(Decimal("0.01"))


def order_tax(o: Order, coef: dict) -> Decimal:
    """税费: 本单已填 tax 用它, 否则 实付×税率。"""
    if o.tax is not None:
        return _d(o.tax)
    return (_d(o.paid_amount) * coef["tax_rate"]).quantize(Decimal("0.01"))


def cost_breakdown(o: Order, coef: dict, as_avg: Decimal = Decimal("0"),
                   aftersales: "Decimal | None" = None, db=None) -> dict:
    """会计总成本逐项明细 (供页面"说明里列明细")。
    aftersales 显式传入(按订单归属, 退款外额外售后)时直接用它; 否则回退 本单冗余列→人均均摊(旧)。
    db 传入: 商品成本走"定制套常规款"口径(第二阶段); db=None 保持旧口径。"""
    if db is None and isinstance(o, Order):
        db = object_session(o)
    if is_returned_refund(o, db):
        expenses = returned_expenses(o)
        extra = (_d(aftersales) if aftersales is not None
                 else _d(extra_aftersales_by_order(db).get(o.order_no, 0)))
        platform = platform_deduction(o, coef)
        tax = order_tax(o, coef)
        return {"physical": expenses["packing"], "freight": expenses["freight"],
                "install_upstairs": expenses["install"], "aftersales": extra,
                "aftersales_estimated": False, "platform": platform, "tax": tax,
                "total": sum(expenses.values()) + extra + platform + tax,
                "paid": _d(o.paid_amount)}
    from app.services import sku_utils
    paid = _d(o.paid_amount)
    # Reporting must not revalue a mixed/custom order from a length-only match.
    # Keep the existing monthly valuation unless exact procurement evidence replaces it.
    physical_detail = physical_cost_breakdown(o, db, allow_regular_size=False)
    phys = physical_detail["final"]
    # 双算护栏(2026-06-20): theoretical_cost(=定价表物理总成本)已内含预测物流+安装;
    # 用 theoretical 的单不再单独加运费/安装行(否则双算)。
    # 已补非木作的工厂账单单(wood_cost_est 非空): physical_cost 已用 theoretical 的非木作部分
    # (含预测物流安装)补回, 此处也不再单独加(防双算)。
    # 定制单(2026-06-26): physical 走木作占比反推已隐含物流安装, 也不单独加(否则双算; 定制恒无 wood_cost_est)。
    # 仅"未补非木作的纯工厂账单单"(actual_cost 非空 且 wood_cost_est 空 且 非定制)才单独加实际运费/安装(向后兼容)。
    _is_custom_o = bool(getattr(o, "is_custom", False)) or sku_utils.is_custom_sku_code(
        getattr(o, "sku_code", None), getattr(o, "product_code", None))
    if physical_detail.get("merged_factory_no"):
        freight = install = Decimal("0")  # already included exactly once
    elif _sample_fixed_blocks(o) is not None:
        # 样块固定值 (用户拍板 2026-07-11): 运费固定5元/单(小包快递, 不在大件物流账单里), 无安装。
        # 与 physical 的样块固定分支同判定; 不读 actual_freight(固定口径, 免数据污染)。
        freight = _SAMPLE_CFG["freight"]
        install = Decimal("0")
    elif o.actual_cost is not None and not _d(getattr(o, "wood_cost_est", None)) and not _is_custom_o:
        freight = _d(o.actual_freight)
        install = _d(o.install_fee) + _d(o.upstairs_fee)
    else:
        freight = Decimal("0")
        install = Decimal("0")
    if aftersales is not None:
        asales = _d(aftersales)
        asales_est = False
    else:
        asales = order_aftersales(o)
        asales_est = asales == 0
        if asales_est:
            asales = as_avg
    platform = platform_deduction(o, coef)
    tax = order_tax(o, coef)
    total = phys + freight + install + asales + platform + tax
    return {
        "physical": phys, "freight": freight, "install_upstairs": install,
        "aftersales": asales, "aftersales_estimated": asales_est,
        "platform": platform, "tax": tax, "total": total, "paid": paid,
    }


def accounting_cost(o: Order, coef: dict, as_avg: Decimal = Decimal("0"),
                    aftersales: "Decimal | None" = None) -> Decimal:
    """会计总成本 (全扣项)。"""
    return cost_breakdown(o, coef, as_avg, aftersales)["total"]


def factory_cost_view(o: Order, db=None, *, breakdown=None) -> dict:
    """Product = wood + accessories + packing; show transport separately once.

    Undecomposable legacy estimates stay visible as an unallocated amount. They
    must not be relabelled as actual accessories or subtracted twice.
    """
    b = breakdown if breakdown is not None else physical_cost_breakdown(o, db, allow_regular_size=False)
    final = _d(b['final'])
    freight = _d(b.get('logistics_component'))
    install = _d(b.get('install_component'))
    split_ok = freight >= 0 and install >= 0 and freight + install <= final
    if not split_ok:
        freight = install = Decimal(0)
    product = final - freight - install
    purchase_evidence = b.get('purchase_cost_evidence') or {}
    applied_keys = set(purchase_evidence.get('applied_link_keys', []))
    applied = [e for e in purchase_evidence.get('entries', []) if e['link_key'] in applied_keys]
    parts_delta = sum((_d(e['allocated_amount'])-_d(e['replaced_estimate'])
                       for e in applied if e['kind']=='accessory'), Decimal(0))
    finished_delta = sum((_d(e['allocated_amount'])-_d(e['replaced_estimate'])
                          for e in applied if e['kind']=='finished_goods'), Decimal(0))
    wood, packing = _d(b['factory_wood']), _d(b['packing'])
    parts = product - wood - packing
    unallocated = Decimal(0)
    additive = _d(b['precap_total']) == final and parts >= 0 and split_ok
    if b['cap_mode'] in ('合并定制暂估', '同规格组合暂估', '子单原价暂估', '定制整单暂估'):
        unallocated, parts = product, Decimal(0)
    elif additive and wood == 0 and o.actual_cost is None and b['cap_mode'] == 'none':
        # A whole-product estimate is not a giant accessory bill. Decompose only
        # when the saved per-order wood/parts components actually reconcile.
        w, p = _d(o.wood_cost_est) + finished_delta, _d(o.est_parts) + parts_delta
        if any(e['kind']=='finished_goods' for e in applied):
            w = sum((_d(e['allocated_amount']) for e in applied if e['kind']=='finished_goods'), Decimal(0))
        if w + p + packing == product:
            wood, parts = w, p
        else:
            unallocated, parts = parts, Decimal(0)
    elif not additive:
        wood = parts = packing = Decimal(0)
        unallocated = product
    evidence = b.get('parts_evidence')
    verified_parts = sum((_d(e['replaced_estimate']) for e in applied if e['kind']=='accessory'), Decimal(0))
    all_parts_verified = (any(e['kind']=='accessory' for e in applied)
                          and o.est_parts is not None and verified_parts == _d(o.est_parts))
    estimated = bool(b.get("factory_bill_pending") or unallocated or (wood and o.actual_cost is None and not any(e['kind']=='finished_goods' for e in applied))
                     or (packing and o.actual_packing is None)
                     or (parts and (not evidence or evidence['remaining_estimate'] > 0) and not all_parts_verified))
    return {'product': product, 'wood': wood, 'parts': parts, 'packing': packing,
            'unallocated': unallocated, 'freight_embedded': freight,
            'install_embedded': install, 'estimated': estimated,
            'parts_evidence': evidence, 'purchase_cost_evidence': purchase_evidence}


def net_profit(o: Order, coef: dict, as_avg: Decimal = Decimal("0"),
               aftersales: "Decimal | None" = None) -> Decimal:
    """利润 = 实付 − 退款 − 会计总成本。"""
    return _d(o.paid_amount) - _d(o.refund_amount) - accounting_cost(o, coef, as_avg, aftersales)


# ── 月度/区间报表共用口径 (月度经营数据 与 经营状况 统一, 用户拍板 2026-06-17) ──────────────
# 退款之外的"额外售后"列: 直接赔付客户/二次上门/返厂打包运费/补发运费/万师傅扣款/好评返。
# 不含 平台内·外售后总成本 与 订单赔付费 —— 那些多半就是已从收入扣过的退款, 再计会重复 (用户 Q2 拍板)。
_AS_EXTRA_FIELDS = ("direct_compensation", "second_visit_fee", "return_pack_freight",
                    "refill_freight", "wanshifu_deduction", "good_review_refund")


def extra_aftersales(db: Session, start: date, end: date) -> Decimal:
    """区间内"退款之外"的额外售后支出合计 (按 processed_at)。两个报表共用, 口径一致。"""
    from app.models.marketing import AfterSales
    cols = [func.coalesce(func.sum(getattr(AfterSales, f)), 0) for f in _AS_EXTRA_FIELDS]
    row = db.execute(
        select(*cols).where(AfterSales.processed_at >= start, AfterSales.processed_at <= end)
    ).one()
    return sum((_d(x) for x in row), Decimal("0"))


_DEFAULT_FIXED_COSTS = [{"name": "房租", "amount": 40000, "period": "yearly", "active": True}]


def fixed_cost_items(db: Session) -> list[dict]:
    """自定义固定成本/管理费用项 (房租/水电/软件/折旧…)。存 setting fin_fixed_cost_items(JSON)。
    未设置过 → 返回默认 [房租 ¥40000/年]; 已设置(哪怕空[]) → 用存的, 这样用户可自由增删 (用户拍板 2026-06-18)。"""
    import json
    raw = settings_service.get(db, "fin_fixed_cost_items", env_fallback=False)
    if raw is None:
        return [dict(x) for x in _DEFAULT_FIXED_COSTS]
    try:
        items = json.loads(raw)
        return items if isinstance(items, list) else []
    except Exception:  # noqa: BLE001
        return []


def fixed_costs_monthly(db: Session) -> Decimal:
    """每月固定成本合计 (年度项 ÷12)。"""
    total = Decimal("0")
    for it in fixed_cost_items(db):
        if not it.get("active", True):
            continue
        amt = _d(it.get("amount"))
        if str(it.get("period")) == "yearly":
            amt = amt / 12
        total += amt
    return total.quantize(Decimal("0.01"))


def refill_cost(db: Session, start: date, end: date, coef: dict) -> dict:
    """补单=刷单 的纯成本 (用户拍板 2026-06-18): 流水本金来回滚抵销(非收入), 真正花出去的是
    平台扣点 + 税费 + 运费 + 佣金。不计商品成本(刷单货回流/不消耗), 不计收入(本金回流)。
    佣金 = 刷单流水(实付) × fin_refill_commission_rate (默认0, 在财务系数设置里填)。"""
    from app.models.order import Order
    from app.services.sales_analytics import settled_sale_clause
    orders = db.execute(
        select(Order).where(
            Order.is_refill == True,  # noqa: E712
            settled_sale_clause(),    # 关闭/取消/全退的补单不计刷单成本(用户铁律: 关闭单100%排除出财务)
            Order.order_date >= start, Order.order_date <= end)
    ).scalars().all()
    gmv = platform = tax = freight = Decimal("0")
    for o in orders:
        gmv += _d(o.paid_amount)
        platform += platform_deduction(o, coef)
        tax += order_tax(o, coef)
        freight += _d(o.actual_freight)
    commission = (gmv * _d(coef.get("fin_refill_commission_rate") or "0")).quantize(Decimal("0.01"))
    total = (platform + tax + freight + commission).quantize(Decimal("0.01"))
    return {"count": len(orders), "gmv": gmv.quantize(Decimal("0.01")),
            "platform": platform.quantize(Decimal("0.01")), "tax": tax.quantize(Decimal("0.01")),
            "freight": freight.quantize(Decimal("0.01")), "commission": commission, "total": total}


def report_terms(o, refunds, aftersales):
    """Apply a verified margin refund to net sales once, removing only its own mirror."""
    from app.services.legacy_order_evidence import VerifiedSplitRefund, NetSettlementRefund
    recorded = _d(o.refund_amount)
    verified = refunds.get(o.order_no)
    if isinstance(verified, NetSettlementRefund):
        if recorded == verified.recorded and verified.paid == _d(o.paid_amount) and not o.is_refill:
            return Decimal(0), aftersales
        return recorded, aftersales
    if isinstance(verified, VerifiedSplitRefund):
        if recorded == verified.recorded and verified.total == _d(o.paid_amount) and not o.is_refill:
            return verified.total, aftersales
        return recorded, aftersales
    amount, mirrored = refunds.get(o.order_no, (Decimal(0), Decimal(0)))
    if (recorded == 0 and 0 < amount <= _d(o.paid_amount) and not o.is_refill
            and 0 <= mirrored <= aftersales):
        return amount, aftersales - mirrored
    return recorded, aftersales


def accounting_summary(db: Session, start: date, end: date) -> dict:
    """全系统统一会计 P&L (用户拍板 2026-06-18: 月度经营/经营状况/逐单核对/销售汇总/大盘 同口径)。

    收入 = Σ(实付 − 退款)  [真实成交、非补单]
    逐单成本 = 商品 + 物流 + 安装上楼 + 平台扣点(实付−实收) + 税 + 额外售后(按订单归属, 退款不重复计)
    区间成本 = 推广 + 人员外包 + 固定成本(房租等) + 补单(刷单)成本
    净利 = 收入 − 逐单成本 − 区间成本
    退款≠售后: 退款已从收入扣过, 售后只算退款之外的额外赔付。
    """
    from app.models.marketing import PromotionFlow
    from app.models.order import Order
    from app.services import sales_analytics
    coef = load_coefficients(db)
    from app.services.legacy_order_evidence import report_refunds
    margin = report_refunds(db)
    as_by_order = extra_aftersales_by_order(db)
    orders = db.execute(
        select(Order).where(
            Order.order_date >= start, Order.order_date <= end,
            accounting_order_clause(), Order.is_refill == False)  # noqa: E712
    ).scalars().all()
    revenue = refund = goods = freight = install = platform = tax = aftersales = Decimal("0")
    goods_est = False
    factory_view = {k: Decimal(0) for k in ('product', 'wood', 'parts', 'packing',
                                          'unallocated', 'freight_embedded', 'install_embedded')}
    factory_estimated = False
    as_count = 0
    sale_count = 0
    for o in orders:
        rf, _as = report_terms(o, margin, _d(as_by_order.get(o.order_no, 0)))
        if sales_analytics.is_settled_sale(o) and not (rf != _d(o.refund_amount) and rf >= _d(o.paid_amount)):
            sale_count += 1
        revenue += _d(o.paid_amount) - rf
        refund += rf
        b = cost_breakdown(o, coef, Decimal("0"), db=db)
        view = factory_cost_view(o, db)
        for key in factory_view:
            factory_view[key] += view[key]
        factory_estimated = factory_estimated or view['estimated']
        goods += b["physical"]; freight += b["freight"]; install += b["install_upstairs"]
        platform += b["platform"]; tax += b["tax"]
        aftersales += _as
        if _as > 0:
            as_count += 1
        if o.actual_cost is None:
            goods_est = True   # 用推演商品成本(工厂未对账)
    from app.services.promotion_statement import period_cost
    promo = period_cost(db, start, end)
    outsourcing, os_est = outsourcing_for_range(db, start, end, coef)
    fixed = fixed_costs_monthly(db) * sum(1 for _ in _iter_months(start, end))
    from app.services.consumer_experience_fee import operating_expenses
    operating = operating_expenses(db, start, end, coef)
    rc = refill_cost(db, start, end, coef)
    order_cost = goods + freight + install + platform + tax + aftersales
    period_cost = promo + outsourcing + fixed + rc["total"] + operating["total"]
    net = revenue - order_cost - period_cost
    return {
        "count": sale_count,
        "returned_count": sum(is_returned_refund(o, db) for o in orders),
        "revenue": revenue, "refund": refund,
        "goods": goods, "goods_estimated": goods_est,
        "factory_view": factory_view, "factory_estimated": factory_estimated,
        "freight": freight, "install": install, "platform": platform,
        "tax": tax, "aftersales": aftersales, "aftersales_count": as_count, "order_cost": order_cost,
        "promo": promo, "outsourcing": outsourcing, "outsourcing_estimated": os_est,
        "fixed": fixed, "refill": rc, "period_cost": period_cost,
        "operating_expenses": operating["total"], "operating_expense_items": operating["items"],
        "total_cost": order_cost + period_cost, "net": net,
        "net_margin": (net / revenue * 100) if revenue else Decimal("0"),
        "coef": coef,
    }


def extra_aftersales_by_order(db: Session) -> dict[str, Decimal]:
    """各订单"退款之外"的额外售后合计 (after_sales.platform_order_no → 金额)。逐单核对用。"""
    from app.models.marketing import AfterSales
    cols = [func.coalesce(func.sum(getattr(AfterSales, f)), 0) for f in _AS_EXTRA_FIELDS]
    out: dict[str, Decimal] = {}
    for row in db.execute(
        select(AfterSales.platform_order_no, *cols).group_by(AfterSales.platform_order_no)
    ).all():
        if row[0]:
            out[row[0]] = sum((_d(x) for x in row[1:]), Decimal("0"))
    return out


def _iter_months(start: date, end: date):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def outsourcing_for_range(db: Session, start: date, end: date, coef: dict) -> tuple[Decimal, bool]:
    """人员外包 (G): 每月预估 = Σ 当月在职人员月工资 (staff_salary_service.monthly_total);
    该月无在职人员(合计=0)时回落 coef fin_outsourcing_monthly。
    当月有实际 OutsourcingExpense 录入时用实际, 但实际 < 工资预估则取工资预估(地板,
    防部分录入月漏算)。返回 (合计, 是否含预估)。
    """
    from app.models.marketing import OutsourcingExpense
    from app.services import staff_salary_service
    fallback_est = _d(coef.get("fin_outsourcing_monthly") or "10000")
    try:
        ey, em, _ = (int(x) for x in str(coef.get("fin_outsourcing_est_since") or "2026-05-01").split("-"))
        est_since = date(ey, em, 1)
    except Exception:  # noqa: BLE001
        est_since = date(2026, 5, 1)
    # 按年月聚合在 Python 做 (跨库: to_char 只 Postgres 有, sqlite 单测会崩)。
    rows = db.execute(
        select(OutsourcingExpense.payment_date, OutsourcingExpense.amount)
        .where(OutsourcingExpense.payment_date >= start, OutsourcingExpense.payment_date <= end)
    ).all()
    actual: dict[str, Decimal] = {}
    for pdate, amt in rows:
        if pdate is None:
            continue
        ym = f"{pdate.year}-{pdate.month:02d}"
        actual[ym] = actual.get(ym, Decimal("0")) + _d(amt)
    total = Decimal("0")
    estimated = False
    for y, m in _iter_months(start, end):
        # 月度人力成本: Σ当月在职人员月工资 (每人有明确在职起 active_from, 本身即时间门)。
        salary_est = staff_salary_service.monthly_total(db, y, m)
        a = actual.get(f"{y}-{m:02d}", Decimal("0"))
        if salary_est > 0:
            # 有在职人员: 工资即该月人力成本, 不受 est_since 限制 (在职起已是时间门)。
            # 实际外包录入更高则取实际(地板防漏), 否则用工资。
            if a > salary_est:
                total += a
            else:
                total += salary_est
                estimated = True
        elif a > 0:
            total += a  # 无在职人员但有实际外包记录 → 用实际
        elif date(y, m, 1) >= est_since:
            total += fallback_est  # 无人无实际 → 回落写死占位 (仅 est_since 后, 防历史月凭空加成本)
            estimated = True
    return total, estimated
