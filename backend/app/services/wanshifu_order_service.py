# -*- coding: utf-8 -*-
"""万师傅安装订单档案: 导入 (38列订单导出) + 淘宝订单配对 + 批注导出。

格式 (用户确认 2026-06-11 起为默认): 表头 3 行 (r1 分组 / r2 字段名 / r3 地址子表头),
数据从第 4 行起。表里没有淘宝订单号, 配对靠多层启发式:
    A phone_full   手机号全等 (虚拟分机号原样)
    B phone_base   手机号主段 (去 -分机)
    D track        物流单号
    C1 name_city   收货姓名全等 + 订单地址含 区名或市名
    C2 name_unique 收货姓名在订单库唯一
候选通过日期、订单状态和身份检查后唯一命中 → matched_order_no;
仅同名/同城不能自动配对，需相同详细收货地址。多候选 → match_method='multi';
全不中 → match_method='none' + 原因写 match_note (2025年单/姓名不存在等)。
幂等: wsf_order_no 唯一, 重导按新值更新非空字段, 配对结果保留人工改过的不覆盖。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.finance import WanshifuOrder
from app.models.order import Order

METHOD_CN = {
    "remark": "备注淘宝单号", "remark_unmatched": "备注单号(订单未导入)",
    "phone_full": "手机号全等", "phone_base": "手机号主段", "track": "物流单号",
    "name_city": "姓名+城市", "name_unique": "姓名唯一",
    "multi": "多候选待人工", "none": "未匹配", "manual": "人工指定",
    "closed": "交易关闭不配对",
    "needs_review": "匹配证据待核",
}

# 万师傅「常用备注」列常直接填淘宝订单号 (用户的"合并单号匹配") — 提取这串数字
_TB_NO_RE = re.compile(r"\d{12,}")
# 「校对后匹配」人工列提取淘宝订单号 (16~19位; ≥15 位避免误抓万师傅单号/电话/样品等文字)
_VERIFIED_NO_RE = re.compile(r"\d{15,}")

# 表头第 2 行字段名 → 模型字段 (按列名取, 不按列号 — 万师傅加列不怕)
_HEADER_MAP = {
    "订单编号": "wsf_order_no",
    "商品序号": "product_sequence",
    "服务类目/类型": "service_type",
    "订单状态": "status",
    "商品类别": "product_category",
    "商品型号": "product_model",
    "客户姓名": "customer_name",
    "客户手机号": "customer_phone",
    "客户旺旺号": "remark_ww",       # 暂存, 有值拼进 remark
    "常用备注": "remark_taobao_no",  # 常直接填淘宝订单号 = 用户的"合并单号匹配"(最高优先配对)
    "订单总净额": "net_amount",
    "订单服务费": "service_fee",
    "下单时间": "created_time",
    "服务完工时间": "finished_time",
    "物流公司": "tracking_company",
    "物流单号": "tracking_no",
    "来源店铺": "source_shop",
}
# 地址 4 列: r2 是「客户地址」+3个空列, r3 是 省/市/区/详细地址 → 按 r3 接管
_ADDR_MAP = {"省": "province", "市": "city", "区": "district", "详细地址": "address"}

# 用户人工加的「校对后匹配」列 = 人工核对后的真实淘宝订单号 = 最高权威匹配源
# (自动配对按收货姓名常对不上 — 订单库多存旺旺昵称; 万师傅旺旺号/常用备注又多为空,
#  故人工校对列是唯一可靠真值)。表头可能在分组行(r1)/字段行(r2)任一位置, 故三行都扫。
_VERIFIED_HEADERS = {"校对后匹配", "人工匹配", "校对后订单号", "人工校对", "人工校对订单号"}


@dataclass
class WsfImportReport:
    parsed: int = 0
    inserted: int = 0
    updated: int = 0
    verified_matched: int = 0   # 按「校对后匹配」人工列落库的单数 (方案1)
    skipped_invalid: int = 0
    errors: list[str] = field(default_factory=list)


def _dec(v: Any) -> Optional[Decimal]:
    if v is None or str(v).strip() == "":
        return None
    try:
        return Decimal(str(v).replace(",", "").replace("¥", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _dt(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _s(v: Any) -> Optional[str]:
    s = str(v).strip() if v is not None else ""
    return s or None


def parse_workbook(wb) -> tuple[list[dict], list[str]]:
    """openpyxl workbook → 行字典列表。按表头文字定位列, 容忍加列/换序。"""
    ws = wb.worksheets[0]
    rows1 = [c.value for c in ws[1]]   # 分组行 (用户加的「校对后匹配」表头常落在此)
    rows2 = [c.value for c in ws[2]]
    rows3 = [c.value for c in ws[3]] if ws.max_row >= 3 else []
    col_of: dict[str, int] = {}
    for i, h in enumerate(rows2):
        key = _HEADER_MAP.get(str(h).strip()) if h else None
        if key:
            col_of[key] = i
    for i, h in enumerate(rows3):
        key = _ADDR_MAP.get(str(h).strip()) if h else None
        if key:
            col_of[key] = i
    # 「校对后匹配」人工列 — 表头可能在 r1/r2/r3 任一行 → 三行都扫, 命中即记为权威人工匹配源
    for hdr in (rows1, rows2, rows3):
        for i, h in enumerate(hdr):
            if h and str(h).strip() in _VERIFIED_HEADERS:
                col_of["verified_order_no"] = i
    missing = [k for k in ("wsf_order_no", "customer_name", "created_time") if k not in col_of]
    out = []
    if missing:
        return out, missing
    for r in ws.iter_rows(min_row=4, values_only=True):
        if not r:
            continue
        idx = col_of["wsf_order_no"]
        no = _s(r[idx]) if idx < len(r) else None
        if not no:
            continue
        rec = {k: (r[i] if i < len(r) else None) for k, i in col_of.items()}
        rec["wsf_order_no"] = no
        out.append(rec)
    return out, missing


def _coalesce_order_records(records: list[dict]) -> tuple[list[dict], list[str]]:
    """One order total, all product lines. Conflicting order facts stop before writes."""
    grouped: dict[str, dict] = {}
    errors: list[str] = []
    product_keys = {"product_category", "product_model", "product_sequence"}
    for rec in records:
        no = rec["wsf_order_no"]
        target = grouped.setdefault(no, {"wsf_order_no": no, "_product_lines": []})
        line = tuple(_s(rec.get(k)) for k in ("product_sequence", "product_category", "product_model"))
        if any(line) and line not in target["_product_lines"]:
            target["_product_lines"].append(line)
        for key, value in rec.items():
            if key in product_keys or _s(value) is None:
                continue
            norm = _dec if key in {"net_amount", "service_fee"} else (_dt if key in {"created_time", "finished_time"} else _s)
            if key in target and norm(target[key]) != norm(value):
                errors.append(f"万师傅订单 {no} 多行的 {key} 冲突，未导入，请核对原始报表")
            else:
                target[key] = value
    for target in grouped.values():
        lines = target["_product_lines"]
        for key, index, limit in (("product_category", 1, 64), ("product_model", 2, 255)):
            target[key] = (" / ".join(line[index] or "（未填）" for line in lines)
                           if any(line[index] for line in lines) else None)
            if target[key] and len(target[key]) > limit:
                errors.append(f"万师傅订单 {target['wsf_order_no']} 商品明细超过字段长度，未导入，禁止截断")
    return list(grouped.values()), errors


def import_workbook(db: Session, wb, *, import_job_id: Optional[int] = None) -> WsfImportReport:
    rep = WsfImportReport()
    recs, missing = parse_workbook(wb)
    if missing:
        rep.errors.append(f"表头缺关键列 {missing}, 请确认是万师傅「订单导出」文件")
        return rep
    rep.parsed = len(recs)
    recs, conflicts = _coalesce_order_records(recs)
    if conflicts:
        rep.errors.extend(conflicts)
        return rep
    existing = {o.wsf_order_no: o for o in db.execute(select(WanshifuOrder)).scalars().all()}
    # 全部淘宝订单号 (用于判定「常用备注」里的单号是否真实存在 → 可直接配对)
    valid_order_nos = {no for (no,) in db.execute(select(Order.order_no)).all() if no}
    for rec in recs:
        # 常用备注里的淘宝订单号 (用户的"合并单号匹配") — 次优先配对依据
        tb_no = None
        m = _TB_NO_RE.search(str(rec.get("remark_taobao_no") or ""))
        if m:
            tb_no = m.group(0)
        # 「校对后匹配」人工核对号 = 最高权威 (覆盖一切启发式/备注; 含跨期/未导入单也照记)
        verified_no = None
        vm = _VERIFIED_NO_RE.search(str(rec.get("verified_order_no") or ""))
        if vm:
            verified_no = vm.group(0)
            rep.verified_matched += 1
        vals = dict(
            service_type=_s(rec.get("service_type")),
            status=_s(rec.get("status")),
            product_category=_s(rec.get("product_category")),
            product_model=_s(rec.get("product_model")),
            customer_name=_s(rec.get("customer_name")),
            customer_phone=_s(rec.get("customer_phone")),
            province=_s(rec.get("province")), city=_s(rec.get("city")),
            district=_s(rec.get("district")), address=_s(rec.get("address")),
            net_amount=_dec(rec.get("net_amount")),
            service_fee=_dec(rec.get("service_fee")),
            created_time=_dt(rec.get("created_time")),
            finished_time=_dt(rec.get("finished_time")),
            tracking_company=_s(rec.get("tracking_company")),
            tracking_no=_s(rec.get("tracking_no")),
            source_shop=_s(rec.get("source_shop")),
        )
        ww = _s(rec.get("remark_ww"))
        remark_bits = []
        if tb_no:
            remark_bits.append(f"淘宝单号:{tb_no}")
        if ww:
            remark_bits.append(f"旺旺号:{ww}")
        if len(rec.get("_product_lines", [])) > 1:
            remark_bits.append("原报表商品明细（非数量）:" + "; ".join(
                f"序号={seq or '未填'},类别={category or '未填'},型号={model or '未填'}"
                for seq, category, model in rec["_product_lines"]))
        if remark_bits:
            vals["remark"] = "; ".join(remark_bits)
        # 备注单号命中真实订单 → 直接配对 (权威, 覆盖启发式; 不覆盖人工指定)
        tb_match = tb_no if (tb_no and tb_no in valid_order_nos) else None
        # 人工校对号在订单库 → 干净配对; 不在库 (早期单/未导入) 仍记匹配但批注提示
        v_note = (None if (verified_no and verified_no in valid_order_nos)
                  else "人工校对; 订单库暂无此单(早期单/待导入)")
        old = existing.get(rec["wsf_order_no"])
        if old is None:
            obj = WanshifuOrder(wsf_order_no=rec["wsf_order_no"],
                                import_job_id=import_job_id, **vals)
            if _is_closed(vals.get("status")):
                # 交易关闭不配对 (用户 2026-07-11, 含人工校对号也不配 — 关闭优先级最高), 单号仅留痕
                obj.match_method = "closed"
                obj.match_note = ("交易关闭, 不参与配对"
                                  + (f" (人工校对号 {verified_no})" if verified_no else "")
                                  + (f" (备注淘宝单号 {tb_no})" if tb_no else ""))
            elif verified_no:
                obj.matched_order_no = verified_no
                obj.match_method = "manual"
                obj.match_note = v_note
            elif tb_match:
                obj.matched_order_no = tb_match
                obj.match_method = "remark"
                obj.match_note = None
            elif tb_no:
                obj.match_note = f"备注淘宝单号 {tb_no} 未在订单库 (主订单未导入?)"
            db.add(obj)
            # 万师傅导出同一单可能出现多行 (商品2/重复行) — 记入 existing,
            # 同文件后续行走更新路径, 否则批内重复撞唯一约束直接 500
            existing[rec["wsf_order_no"]] = obj
            rep.inserted += 1
        else:
            # Extra product lines must not erase retained/manual remarks or old
            # Taobao references absent from today's platform export.
            if len(rec.get("_product_lines", [])) > 1 and old.remark:
                incoming = vals.get("remark") or ""
                if incoming and incoming not in old.remark:
                    vals["remark"] = old.remark + "; " + incoming
                else:
                    vals["remark"] = old.remark
            # 重导更新非空字段 (状态/完工时间会推进)
            changed = False
            for k, v in vals.items():
                if v is not None and getattr(old, k) != v:
                    setattr(old, k, v)
                    changed = True
            # 人工校对号最高权威: 以最新校对为准, 覆盖旧的一切匹配 (含旧 manual)。
            # 例外: 交易关闭单不配对(用户 2026-07-11, 关闭优先级高于人工校对) — 防重导回灌
            if verified_no and _is_closed(old.status):
                pass   # 留给 match_orders 自愈标 closed
            elif verified_no and old.matched_order_no != verified_no:
                old.matched_order_no = verified_no
                old.match_method = "manual"
                old.match_note = v_note
                changed = True
            # 否则备注单号权威配对: 覆盖非人工的旧配对结果 (以用户提供的备注为准); 交易关闭不配对
            elif (not verified_no) and tb_match and not _is_closed(old.status) and old.match_method != "manual" and old.matched_order_no != tb_match:
                old.matched_order_no = tb_match
                old.match_method = "remark"
                old.match_note = None
                changed = True
            if changed:
                rep.updated += 1
    db.flush()
    return rep


# ---------------- 配对 ----------------

def _base_phone(p: Optional[str]) -> str:
    if not p:
        return ""
    m = re.match(r"(1\d{10})", re.sub(r"\D", "", p.split("-")[0]))
    return m.group(1) if m else ""


def _is_closed(status: Optional[str]) -> bool:
    """交易关闭判定 (用户 2026-07-11: 关闭单需排除)。实库状态串带后缀"交易关闭（自动关单）",
    用包含判避免等值漏网; 现有其余状态(交易成功/服务中…/待确认验收)均不含"关闭"。"""
    return "关闭" in (status or "")


_AUTO_METHODS = {"phone_full", "phone_base", "track", "name_city", "name_unique"}
_CN_TZ = timezone(timedelta(hours=8))


def _phone_parts(value):
    """Only a complete mobile number is comparable; masked/unknown text is not a conflict."""
    value = re.sub(r"\s+", "", value or "")
    match = re.fullmatch(r"(?:\+?86)?(1\d{10})(?:[-转](\d+))?", value)
    return match.groups() if match else None


def _compact(value):
    return re.sub(r"[\s,，。;；、]+", "", value or "")


def _detail_address(w, order):
    left, right = _compact(w.address).removeprefix("中国"), _compact(order.customer_address).removeprefix("中国")
    # Compare complete detailed addresses after removing the same known region prefix.
    for region, suffix in ((w.province, "省"), (w.city, "市"), (w.district, "")):
        if not region:
            continue
        bare = region.removesuffix(suffix) if suffix else region
        tokens = sorted({region, bare, bare + suffix}, key=len, reverse=True)
        for token in tokens:
            left = left.removeprefix(token)
            right = right.removeprefix(token)
    return left, right


def _region_conflict(w, order):
    address = _compact(order.customer_address).removeprefix("中国")
    # 淘宝可能分两列导出直辖市，例如“重庆 重庆市”。只合并开头重复的同一市名。
    repeated = re.match(r"^(北京|上海|天津|重庆)\1市", address)
    if repeated:
        if w.province and w.province.removesuffix("市") != repeated[1]:
            return True
        address = address[len(repeated[1]):]
    province = re.match(r"^([\u4e00-\u9fff]{2,3})省", address)
    if province:
        if w.province and w.province.removesuffix("省") != province[1]:
            return True
        address = address[province.end():]
    # Autonomous regions and renamed districts have aliases; do not guess a conflict.
    city = re.match(r"^([^省市区县]{2,7})市", address)
    return bool(city and w.city and w.city.removesuffix("市") != city[1])


def review_match(w: WanshifuOrder, order: Optional[Order], *, method=None) -> dict:
    """Pure review: never unbind an old record or rewrite its money.

    Explicit manual/remark references keep their established authority. Unlabelled
    historical links retain their old policy; they are not reported as verified.
    All known heuristic links must pass the same checks as a new match.
    """
    method = w.match_method if method is None else method
    if _is_closed(w.status):
        return {"state": "closed", "allow_cost_write": False, "reasons": ["万师傅交易已关闭"]}
    if method in {"manual", "remark"}:
        return {"state": "explicit_reference", "allow_cost_write": True, "reasons": []}
    if not method and w.matched_order_no:
        return {"state": "legacy_preserved", "allow_cost_write": True,
                "reasons": ["历史绑定未记录匹配方式，保留原口径，未视为重新核验通过"]}
    if not w.matched_order_no and method not in _AUTO_METHODS:
        return {"state": "pending_review" if method == "needs_review" else "unmatched",
                "allow_cost_write": False,
                "reasons": [w.match_note or "尚未匹配淘宝订单"]}
    reasons = []
    if order is None:
        reasons.append("未找到对应淘宝订单")
    elif method in _AUTO_METHODS:
        dates = [t.astimezone(_CN_TZ).date() if t.tzinfo else t.date()
                 for t in (w.created_time, w.finished_time) if t]
        if not dates or not order.order_date:
            reasons.append("缺下单或服务日期，不能自动确认先后顺序")
        elif order.order_date > min(dates):
            reasons.append("淘宝下单晚于安装下单或完工日期")
        if order.status in {"cancelled", "canceled", "closed"} or any(
                word in (order.status or "") for word in ("取消", "关闭")):
            reasons.append("淘宝订单已取消或关闭")
        if re.search(r"木样|样块|小样|色板", (order.product_name or "") + " " + (order.sku or "")):
            reasons.append("木样/样块订单不能自动承接家具服务费用")
        wp, op = _phone_parts(w.customer_phone), _phone_parts(order.customer_phone)
        if wp and op and wp != op:
            # Different extensions may be different recipients behind one virtual number.
            reasons.append("完整电话或虚拟号分机不一致")
        left, right = _detail_address(w, order)
        # A precise street/building and number on both sides is evidence; a city alone is not.
        left_numbers = set(re.findall(r"\d+(?:-\d+)?号", left))
        right_numbers = set(re.findall(r"\d+(?:-\d+)?号", right))
        if left_numbers and right_numbers and left_numbers.isdisjoint(right_numbers):
            reasons.append("双方详细地址含不同门牌，需核对")
        if _region_conflict(w, order):
            reasons.append("地址省市不一致")
        if method == "phone_full" and not (wp and wp == op):
            reasons.append("原完整电话匹配依据已不成立")
        elif method == "track" and not (w.tracking_no and w.tracking_no.strip() == (order.tracking_no or "").strip()):
            reasons.append("原物流单号匹配依据已不成立")
        elif method in {"name_city", "name_unique", "phone_base"}:
            if not (w.customer_name and w.customer_name.strip() == (order.customer_name or "").strip()
                    and len(left) >= 6 and left == right and re.search(r"\d", left)):
                reasons.append("仅同名/同城/电话主段不足，缺相同详细收货地址")
    else:
        reasons.append("尚无可确认的自动匹配依据")
    return {"state": "pending_review" if reasons else "verified_auto",
            "allow_cost_write": not reasons, "reasons": list(dict.fromkeys(reasons))}


def match_orders(db: Session, *, only_unmatched: bool = True) -> dict:
    """给未绑定档案配单；only_unmatched=False还复核旧绑定，不自动迁移旧费用。"""
    orders = db.execute(select(Order)).scalars().all()
    by_no = {o.order_no: o for o in orders}
    by_phone_full: dict[tuple, set] = {}
    by_phone_base: dict[str, set] = {}
    by_track: dict[str, set] = {}
    by_name: dict[str, list] = {}
    for o in orders:
        phone = _phone_parts(o.customer_phone)
        if phone:
            by_phone_full.setdefault(phone, set()).add(o.order_no)
            by_phone_base.setdefault(phone[0], set()).add(o.order_no)
        if o.tracking_no:
            by_track.setdefault(o.tracking_no.strip(), set()).add(o.order_no)
        if o.customer_name:
            by_name.setdefault(o.customer_name.strip(), []).append(o)

    # 交易关闭不占淘宝订单 (用户 2026-07-11): 服务未发生(自动关单/重发单)。自愈: 先配上、
    # 重导后状态推进成关闭的旧配对, 每轮解绑 —— 含人工指定/人工校对的(用户同日裁定一并解绑,
    # 关闭优先级最高; 原单号留在批注可追溯)。
    counts = {"matched": 0, "multi": 0, "none": 0, "closed": 0, "closed_cleared": 0,
              "pending_review": 0, "preserved": 0}
    for w in db.execute(select(WanshifuOrder).where(
            WanshifuOrder.matched_order_no.isnot(None))).scalars().all():
        if _is_closed(w.status):
            prev = w.matched_order_no
            w.matched_order_no = None
            w.match_method = "closed"
            w.match_note = f"交易关闭, 不参与配对 (原配对 {prev})"
            counts["closed_cleared"] += 1

    stmt = select(WanshifuOrder)
    if only_unmatched:
        stmt = stmt.where(WanshifuOrder.matched_order_no.is_(None),
                          # 人工指定过的不重算
                          (WanshifuOrder.match_method.is_(None))
                          | (WanshifuOrder.match_method != "manual"))
    for w in db.execute(stmt).scalars().all():
        if _is_closed(w.status):
            if w.match_method != "closed":
                w.match_method = "closed"
                w.match_note = "交易关闭, 不参与配对"
            counts["closed"] += 1
            continue
        # A requested recheck must not silently move a historical fee to another order.
        # Imported/manual exact references and old automatic bindings remain traceable.
        if w.matched_order_no or w.match_method == "manual":
            counts["preserved"] += 1
            if w.matched_order_no and not review_match(w, by_no.get(w.matched_order_no))["allow_cost_write"]:
                counts["pending_review"] += 1
            continue
        method, nos = None, set()
        phone = _phone_parts(w.customer_phone)
        if phone and phone in by_phone_full:
            method, nos = "phone_full", by_phone_full[phone]
        if not method:
            b = phone[0] if phone else None
            if b and b in by_phone_base:
                method, nos = "phone_base", by_phone_base[b]
        if not method and w.tracking_no and w.tracking_no in by_track:
            method, nos = "track", by_track[w.tracking_no]
        if not method and w.customer_name:
            nc = by_name.get(w.customer_name, [])
            ac = {o.order_no for o in nc if o.customer_address
                  and ((w.district and w.district in o.customer_address)
                       or (w.city and w.city in o.customer_address))}
            if ac:
                method, nos = "name_city", ac
            elif len(nc) == 1:
                method, nos = "name_unique", {nc[0].order_no}
        if method:
            checked = {no: review_match(w, by_no[no], method=method) for no in nos}
            nos = {no for no, review in checked.items() if review["allow_cost_write"]}
            if not nos:
                w.match_method = "needs_review"
                w.match_note = "；".join(sorted({reason for review in checked.values()
                                               for reason in review["reasons"]}))
                counts["pending_review"] += 1
                continue
        if method and len(nos) == 1:
            w.matched_order_no = next(iter(nos))
            w.match_method = method
            w.match_note = None
            counts["matched"] += 1
        elif method:
            w.match_method = "multi"
            w.match_note = f"{METHOD_CN[method]}命中多个候选: {'/'.join(sorted(nos)[:5])}"
            counts["multi"] += 1
        else:
            w.match_method = "none"
            if w.created_time and w.created_time.year <= 2025:
                w.match_note = "2025年订单, 系统从2026年起算, 主订单未导入"
            elif w.customer_name and w.customer_name not in by_name:
                w.match_note = "订单库无此收货姓名 (订单多存旺旺昵称/未填客户信息), 虚拟电话对不上"
            else:
                w.match_note = "姓名有同名但城市对不上"
            counts["none"] += 1
    db.flush()
    return counts


def build_annotated_workbook(db: Session):
    """档案 → xlsx (含匹配批注列), 给用户人工核对。"""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "万师傅订单匹配"
    headers = ["万师傅单号", "状态", "商品类别", "客户姓名", "客户手机号",
               "省", "市", "区", "详细地址", "净额", "服务费", "下单时间",
               "匹配订单号", "匹配方式", "批注", "匹配复核状态", "匹配复核说明"]
    ws.append(headers)
    by_no = {o.order_no: o for o in db.execute(select(Order)).scalars().all()}
    for w in db.execute(select(WanshifuOrder).order_by(
            WanshifuOrder.created_time.desc().nullslast())).scalars().all():
        review = review_match(w, by_no.get(w.matched_order_no))
        ws.append([
            w.wsf_order_no, w.status, w.product_category, w.customer_name,
            w.customer_phone, w.province, w.city, w.district, w.address,
            float(w.net_amount) if w.net_amount is not None else None,
            float(w.service_fee) if w.service_fee is not None else None,
            w.created_time.strftime("%Y-%m-%d %H:%M") if w.created_time else None,
            w.matched_order_no,
            METHOD_CN.get(w.match_method or "", w.match_method),
            w.match_note,
            {"pending_review": "待复核", "verified_auto": "自动匹配证据通过",
             "explicit_reference": "人工或备注指定", "legacy_preserved": "历史绑定保留未复核",
             "closed": "交易关闭", "unmatched": "未配对"}[review["state"]],
            "；".join(review["reasons"]),
        ])
    return wb
