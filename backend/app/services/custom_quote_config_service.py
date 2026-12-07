"""全定制报价参数配置 (后台可调).

集中存放报价引擎用到的所有可调参数, 存在 system_settings 的一个 JSON 里:
  - 利润系数 (工厂 / 畔色)
  - 投影面积对照 (类型 + 系数)
  - 木材/配件单价表 (元 per 计价单位)
  - 人工费表 (品类 × 小/中/大)
  - 打包费 (小/中/大)
  - 大小判定规则 (品类 → [大阈值, 中阈值], 按长度 m)

默认值来自用户「全定制算价 v0.5」+ 人工费物料表。前端设置界面读写本配置。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.services import settings_service

_KEY = "custom_quote_config"

# 用户人工费表 [小, 中, 大]
_LABOR = {
    "床": [600, 700, 780], "床头柜": [220, 260, 320], "梳妆台": [600, 700, 800],
    "斗柜": [600, 800, 1000], "镜子": [400, 500, 600], "电视柜": [420, 560, 700],
    "茶几": [400, 500, 600], "组合柜": [300, 436, 500], "小推车": [400, 500, 600],
    "餐边柜": [840, 1070, 1480], "餐桌": [300, 400, 500], "餐凳": [300, 350, 400],
    "岛台": [600, 800, 1000], "书柜": [800, 1000, 1200], "书桌": [700, 800, 900],
    "升降桌": [600, 700, 800], "鞋柜": [900, 1070, 1200], "衣帽架": [300, 300, 300],
}

# 大小判定: 品类 → [大阈值, 中阈值] (长度 m); 长≥大→大, ≥中→中, else 小
_SIZE_RULES = {
    "床": [1.6, 1.35], "床头柜": [0.5, 0.35], "梳妆台": [1.2, 0.8], "斗柜": [1.8, 1.4],
    "镜子": [0.8, 0.6], "电视柜": [2.0, 1.4], "茶几": [1.4, 1.0], "组合柜": [0.8, 0.6],
    "小推车": [0.8, 0.6], "餐边柜": [2.1, 1.4], "餐桌": [2.0, 1.4], "餐凳": [1.6, 1.3],
    "岛台": [1.4, 0.9], "书柜": [1.2, 0.9], "书桌": [1.4, 1.0], "升降桌": [1.8, 1.4],
    "鞋柜": [1.2, 0.9], "衣帽架": [0, 0],
}

# 木材/配件单价 (元 per ㎡/米/付/个/组), 来自全定制算价表 + 《玻璃价格整理》表
_GLASS_BASE_PRICES = {
    "普通白色玻璃-5cm": 30, "普通白色玻璃-5mm": 30,
    "普通白色玻璃-8cm": 60, "普通白色玻璃-8mm": 60,
    "长虹玻璃-5cm": 55, "长虹玻璃-5mm": 55,
    "超白长虹玻璃-5cm": 65, "超白长虹玻璃-5mm": 65,
    "超白长虹玻璃-8cm": 160, "超白长虹玻璃-8mm": 160,
    "玉砂玻璃-5cm": 45, "玉砂玻璃-5mm": 45,
    "玉砂玻璃-8cm": 95, "玉砂玻璃-8mm": 95,
    "油砂玻璃-5cm": 95, "油砂玻璃-5mm": 95,
    "油砂玻璃-8cm": 120, "油砂玻璃-8mm": 120,
    "茶色玻璃-5cm": 55, "茶色玻璃-5mm": 55,
    "茶色玻璃-8cm": 105, "茶色玻璃-8mm": 105,
    "灰色玻璃-5cm": 55, "灰色玻璃-5mm": 55,
    "灰色玻璃-8cm": 105, "灰色玻璃-8mm": 105,
    "水波纹玻璃-5cm": 95, "水波纹玻璃-5mm": 95,
    "水波纹玻璃-8cm": 160, "水波纹玻璃-8mm": 160,
    "石头纹玻璃-5cm": 95, "石头纹玻璃-5mm": 95,
    "水晶玻璃-5cm": 95, "水晶玻璃-5mm": 95,
    "镜子玻璃-5cm": 60, "镜子玻璃-5mm": 60,
    "小灯芯玻璃-5cm": 95, "小灯芯玻璃-5mm": 95,
    "小灯芯玻璃-8cm": 160, "小灯芯玻璃-8mm": 160,
}

_GLASS_PROCESS_PRICES = {
    "玻璃磨边-通用": (2, "米"),
    "玻璃车边-5cm": (5, "米"),
    "玻璃车边-8cm": (16, "米"),
    "玻璃打孔-通用": (2, "个"),
    "玻璃缺口/开孔-起步": (5, "处"),
    "钢化玻璃-5cm普通/小片": (6, "片"),
    "钢化玻璃-5cm大片": (12, "片"),
    "钢化玻璃-8cm普通/小片": (12, "片"),
    "钢化玻璃-8cm大片": (25, "片"),
}

_PRICES = {
    "黑胡桃木-2.2cm": 500, "白橡木-2.2cm": 300, "樱桃木-2.2cm": 300, "白蜡木-2.2cm": 300,
    "红橡木-2.2cm": 240, "榉木-2.2cm": 280, "实木多层板1.8cm": 220, "海洋板1.8cm": 100, "樱桃木-2.8cm": 520,
    "12mm普通岩板": 200, "12mm洞石岩板": 400, "9mm洞石下挂岩板": 660, "洞石背板": 95,
    "超白玻璃": 250, "钢化玻璃": 250, "抽屉轨道": 22, "电力轨道": 368, "五金件": 100,
    **_GLASS_BASE_PRICES,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "factory_profit_rate": 0.25,    # 工厂利润系数
    "panse_profit_rate": 0.15,      # 畔色利润系数 (售价毛利, 除法)
    "safety_rate": 1.05,            # 保守上浮系数 (宁高不低, 防低估亏本)
    # 盈亏平衡工厂价 (净不亏 = 售价 − 全部非工厂成本): 报价侧无真实订单, 用这两率估平台扣点+税
    # (订单/对账侧用定价表 accounting_cost 里的真实扣点/税, 不用这两个默认)。
    "platform_fee_rate": 0.05,      # 平台扣点率 (售价占比, 淘宝/天猫扣点; 后台按你实际改)
    "tax_rate": 0.0,                # 税率 (售价占比; 默认0, 需要开票计税时填)
    # 普通定制·增减部位逐部位算价 (参考程序 style-customization 逻辑, 系数用我们自己的, 后台可调):
    "style_labor_ratio": 0.30,      # 增减部位人工 = 材料成本 × 此 (≈出厂人工占比23.08%的等价: 0.30/1.30)
    "style_remove_credit": 0.85,    # 删除部位只返还此比例「材料成本」(决策①: 删件只省料, 不退人工/利润; 铁律「只高不低」)
    # 油漆/上色为【最终零售追加价】, 不再套部位人工/厂利/畔色利润。尺寸只做温和修正:
    # 80%固定开机/调色成本 + 20%按喷涂面积变化。标准餐桌≈250, 标准餐边柜≈350。
    "paint_table_base": 250,
    "paint_sideboard_base": 350,
    "paint_fixed_ratio": 0.80,
    "competitor_coupon_rate": 0.08,  # 竞品通用平台券率 (券后价对照, 显示减额)
    "projection_type": "front",     # front=正面投影(宽×高) / top=俯视(宽×深)
    "projection_rate": 900,         # 投影面积对照系数 元/㎡
    "packing": [100, 200, 400],     # 打包费 [小,中,大]
    "freight": [100, 100, 150],     # 运费 [小,中,大]
    "install": [50, 100, 150],      # 上门安装费 [小,中,大]
    "labor": _LABOR,
    "size_rules": _SIZE_RULES,
    # A6 尺寸合理性: 长度 > 该品类「大阈值」×此系数 → 判该品类不合理
    # (防 1.5m 被判成床头柜: 床头柜大阈 0.5 × 1.6 = 0.8m 为上限)
    "size_sanity_factor": 1.6,
    "prices": _PRICES,
    # 《玻璃价格整理》加工及钢化辅料参数（元）
    "glass_edge_polish_per_m": 2.0,     # 玻璃磨边-通用 2元/米周长
    "glass_bevel_5mm_per_m": 5.0,       # 玻璃车边-5cm 5元/米周长
    "glass_bevel_8mm_per_m": 16.0,      # 玻璃车边-8cm 16元/米周长
    "glass_hole_each": 2.0,             # 玻璃打孔-通用 2元/孔
    "glass_notch_min": 5.0,             # 玻璃缺口/开孔-起步 5元/处
    "glass_temper_5mm_small": 6.0,      # 钢化玻璃-5cm普通/小片 6元/片
    "glass_temper_5mm_large": 12.0,     # 钢化玻璃-5cm大片 12元/片
    "glass_temper_8mm_small": 12.0,     # 钢化玻璃-8cm普通/小片 12元/片
    "glass_temper_8mm_large": 25.0,     # 钢化玻璃-8cm大片 25元/片
    "glass_large_piece_area_m2": 0.50,  # 单片面积≥0.50㎡按大片计钢化费
}


def seed_quote_materials(db: Session) -> dict:
    """把配置里的木价/人工/打包运费安装 写进物料表 (幂等 upsert by name)。

    生产 bootstrap 用: 跑一次后报价就从物料表读真实数据; 之后用户在物料表/飞书改即生效。
    返回 {created, updated}。
    """
    from app.models.material import Material

    existing = {m.name: m for m in db.query(Material).all()}
    created = updated = seq = 0

    def _up(name: str, price, unit: str, prefix: str):
        nonlocal created, updated, seq
        if not name or price is None:
            return
        if name in existing:
            existing[name].price = price
            updated += 1
        else:
            seq += 1
            m = Material(code=f"{prefix}-{seq:04d}", name=name, price=price, unit=unit)
            db.add(m)
            existing[name] = m
            created += 1

    cfg = dict(DEFAULT_CONFIG)
    for mat, price in cfg["prices"].items():
        if mat.endswith(("5mm", "8mm")):
            continue
        _up(mat, price, "平方米", "QM")
    for proc_name, (proc_price, proc_unit) in _GLASS_PROCESS_PRICES.items():
        _up(proc_name, proc_price, proc_unit, "QG")
    for t, vals in cfg["labor"].items():
        for sz, p in zip(["小", "中", "大"], vals):
            _up(f"{t}-人工费-{sz}型", p, "个", "QL")
    for sz, i in [("小", 0), ("中", 1), ("大", 2)]:
        _up(f"打包费用-{sz}型家具", cfg["packing"][i], "个", "QF")
        _up(f"运费-{sz}型家具", cfg["freight"][i], "个", "QF")
        _up(f"上门安装费-{sz}型家具", cfg["install"][i], "个", "QF")
    db.flush()
    return {"created": created, "updated": updated}


def get_config(db: Session) -> dict:
    """读配置; 缺失的键与嵌套字典新增默认项均自动补全 (向后兼容新增参数与新增材料单价)。"""
    raw = settings_service.get(db, _KEY, env_fallback=False)
    cfg = {
        k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
        for k, v in DEFAULT_CONFIG.items()
    }
    if raw:
        try:
            stored = json.loads(raw)
            if isinstance(stored, dict):
                for k, v in stored.items():
                    if isinstance(cfg.get(k), dict) and isinstance(v, dict):
                        cfg[k] = {**cfg[k], **v}
                    else:
                        cfg[k] = v
        except (ValueError, TypeError):
            pass
    return cfg


def save_config(db: Session, patch: dict) -> dict:
    """合并写入 (只覆盖传入的键)，返回完整配置。"""
    cfg = get_config(db)
    cfg.update({k: v for k, v in patch.items() if k in DEFAULT_CONFIG})
    settings_service.set_value(db, _KEY, json.dumps(cfg, ensure_ascii=False),
                               description="全定制报价参数")
    return cfg


def classify_size(cfg: dict, product_type: str, length_m: float) -> str:
    """按长度判定 小/中/大。"""
    rule = cfg.get("size_rules", {}).get(product_type)
    if not rule:
        return "中"
    big, mid = rule
    if length_m >= big:
        return "大"
    if length_m >= mid:
        return "中"
    return "小"


def size_plausible(cfg: dict, category: str | None, length_m: float | None) -> bool:
    """品类×长度是否合理 (A6 防误判: 1.5m 不该判成床头柜)。

    规则: 长度 ≤ 该品类「大阈值」× size_sanity_factor → 合理。
    无长度 / 品类无 size_rules / 大阈值为 0(如衣帽架) → 不判定 (返回 True 不拦)。
    category 取末级 (Product.category 形如「卧室-床头柜」, size_rules 键为末级名)。
    """
    if not category or not length_m:
        return True
    leaf = category.split("-")[-1]
    rule = (cfg.get("size_rules") or {}).get(leaf)
    if not rule or not rule[0]:
        return True
    factor = float(cfg.get("size_sanity_factor", 1.6) or 1.6)
    return float(length_m) <= float(rule[0]) * factor


_SIZE_IDX = {"小": 0, "中": 1, "大": 2}


def _material_price(db, name: str) -> float | None:
    """查物料表单价 (配件价格表 = 唯一数据源, 与导入/飞书联动)。

    先精确名匹配, 再"包含"模糊匹配; 查不到返回 None 让上层回落配置默认。
    """
    if db is None or not name:
        return None
    from sqlalchemy import func, select
    from app.models.material import Material
    row = db.execute(select(Material.price).where(Material.name == name)).scalar_one_or_none()
    if row is None:
        # 模糊匹配排除 样块/样品/小样(防¥24样块这类低价乱入); 多条命中取名字最短的(最接近精确)
        hit = db.execute(
            select(Material.price).where(
                Material.name.like(f"%{name}%"), Material.price.isnot(None),
                ~Material.name.like("%样块%"),
                ~Material.name.like("%样品%"),
                ~Material.name.like("%小样%"),
            ).order_by(func.length(Material.name)).limit(1)
        ).first()
        row = hit[0] if hit else None
    return float(row) if row is not None else None


def lookup_price(cfg: dict, material: str, db=None) -> float:
    """材料单价: 物料表优先, 配置兜底。

    配置兜底: 先精确键; 没有则取"同材种(去厚度)"任一价当近似。
    (旧版 split("-")[0] 当键去查必为 0 —— 配置键都带厚度如「黑胡桃木-2.2cm」, 丢厚度后查无此键。)
    """
    p = _material_price(db, material)
    if p is not None:
        return p
    prices = cfg.get("prices", {})
    if material in prices:
        return float(prices[material])
    species = material.split("-")[0]
    same = [v for k, v in prices.items() if k.split("-")[0] == species]
    return float(same[0]) if same else 0.0


def lookup_labor(cfg: dict, product_type: str, length_m: float, db=None) -> float:
    """人工费 (品类 × 大小): 物料表「{品类}-人工费-{小/中/大}型」优先, 配置兜底。"""
    size = classify_size(cfg, product_type, length_m)
    p = _material_price(db, f"{product_type}-人工费-{size}型")
    if p is not None:
        return p
    row = cfg.get("labor", {}).get(product_type)
    return float(row[_SIZE_IDX[size]]) if row else 0.0


def _by_size(cfg: dict, key: str, default: list, product_type: str, length_m: float,
             mat_name_fmt: str, db=None) -> float:
    """按大小取费用: 物料表优先 (名如「打包费用-中型家具」), 配置兜底。"""
    size = classify_size(cfg, product_type, length_m)
    p = _material_price(db, mat_name_fmt.format(size=size))
    if p is not None:
        return p
    arr = cfg.get(key, default)
    return float(arr[_SIZE_IDX[size]])


def lookup_packing(cfg: dict, product_type: str, length_m: float, db=None) -> float:
    return _by_size(cfg, "packing", [100, 200, 400], product_type, length_m, "打包费用-{size}型家具", db)


def lookup_freight(cfg: dict, product_type: str, length_m: float, db=None) -> float:
    return _by_size(cfg, "freight", [100, 100, 150], product_type, length_m, "运费-{size}型家具", db)


def lookup_install(cfg: dict, product_type: str, length_m: float, db=None) -> float:
    return _by_size(cfg, "install", [50, 100, 150], product_type, length_m, "上门安装费-{size}型家具", db)


def is_structured_glass_material(material: str | None) -> bool:
    """是否为《玻璃价格整理》中的精确玻璃分项（带 5cm/8cm/5mm/8mm 厚度规格）。"""
    m = (material or "").strip()
    if not m or ("玻璃" not in m and "镜子" not in m):
        return False
    return m in _GLASS_BASE_PRICES or any(tag in m for tag in ("-5cm", "-8cm", "-5mm", "-8mm"))


def compute_glass_piece_cost(
    cfg: dict,
    *,
    material: str,
    unit_price: float,
    length_cm: float,
    width_cm: float,
    qty: float = 1.0,
    bevel: bool = False,
    holes: int = 0,
    notches: int = 0,
    tempered: bool = True,
    db=None,
) -> tuple[float, str, float]:
    """按《玻璃价格整理》计算玻璃成本 = 原片面积费 + 四周磨边/车边 + 钢化费 + 打孔/缺口。

    返回 (总材料及加工成本元, 可读公式说明, 总面积㎡)。镜子默认不计钢化费。
    """
    if length_cm <= 0 or width_cm <= 0 or unit_price <= 0:
        return 0.0, "玻璃按㎡及周长计价但缺尺寸或单价→0", 0.0
    q = max(0.0, float(qty or 1.0))
    piece_area = (float(length_cm) / 100.0) * (float(width_cm) / 100.0)
    total_area = piece_area * q
    perimeter_m = 2.0 * (float(length_cm) + float(width_cm)) / 100.0
    is_8mm = any(tag in (material or "") for tag in ("8cm", "8mm"))
    is_mirror = "镜子" in (material or "")

    base_cost = total_area * float(unit_price)
    parts_txt = [f"原片{piece_area:.3f}㎡×{q:g}×{unit_price:g}={base_cost:.2f}"]
    extra_cost = 0.0

    # 磨边/车边（按周长米）
    if bevel:
        bevel_key = "玻璃车边-8cm" if is_8mm else "玻璃车边-5cm"
        bevel_rate = _material_price(db, bevel_key)
        if bevel_rate is None:
            bevel_rate = float(cfg.get("glass_bevel_8mm_per_m" if is_8mm else "glass_bevel_5mm_per_m", 16.0 if is_8mm else 5.0))
        c_edge = perimeter_m * q * bevel_rate
        extra_cost += c_edge
        parts_txt.append(f"车边{perimeter_m:.2f}m×{q:g}×{bevel_rate:g}={c_edge:.2f}")
    else:
        edge_rate = _material_price(db, "玻璃磨边-通用")
        if edge_rate is None:
            edge_rate = float(cfg.get("glass_edge_polish_per_m", 2.0))
        c_edge = perimeter_m * q * edge_rate
        extra_cost += c_edge
        parts_txt.append(f"磨边{perimeter_m:.2f}m×{q:g}×{edge_rate:g}={c_edge:.2f}")

    # 钢化费用（镜子除外）
    if tempered and not is_mirror:
        large_thr = float(cfg.get("glass_large_piece_area_m2", 0.50) or 0.50)
        is_large = piece_area >= large_thr
        if is_8mm:
            t_name = "钢化玻璃-8cm大片" if is_large else "钢化玻璃-8cm普通/小片"
            t_def = float(cfg.get("glass_temper_8mm_large" if is_large else "glass_temper_8mm_small", 25.0 if is_large else 12.0))
        else:
            t_name = "钢化玻璃-5cm大片" if is_large else "钢化玻璃-5cm普通/小片"
            t_def = float(cfg.get("glass_temper_5mm_large" if is_large else "glass_temper_5mm_small", 12.0 if is_large else 6.0))
        t_rate = _material_price(db, t_name)
        if t_rate is None:
            t_rate = t_def
        c_temp = q * t_rate
        extra_cost += c_temp
        parts_txt.append(f"钢化({'大片' if is_large else '小片'}){q:g}×{t_rate:g}={c_temp:.2f}")

    if int(holes or 0) > 0:
        h_rate = _material_price(db, "玻璃打孔-通用")
        if h_rate is None:
            h_rate = float(cfg.get("glass_hole_each", 2.0))
        c_hole = int(holes) * q * h_rate
        extra_cost += c_hole
        parts_txt.append(f"打孔{int(holes)}×{q:g}×{h_rate:g}={c_hole:.2f}")

    if int(notches or 0) > 0:
        n_rate = _material_price(db, "玻璃缺口/开孔-起步")
        if n_rate is None:
            n_rate = float(cfg.get("glass_notch_min", 5.0))
        c_notch = int(notches) * q * n_rate
        extra_cost += c_notch
        parts_txt.append(f"缺口{int(notches)}×{q:g}×{n_rate:g}={c_notch:.2f}")

    total = round(base_cost + extra_cost, 2)
    return total, "+".join(parts_txt), total_area
