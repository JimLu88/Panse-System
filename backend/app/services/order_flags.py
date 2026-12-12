"""订单「远期(挂起)/激活」判定 —— 看板 + 工厂推送共用一套口径 (2026-07-08)。

业务: 远期单(未激活)不推工厂、不占单号(挂起); 备注改「开始制作」等激活词 → 才推工厂、拿新单号。
判词从 api/orders.py 抽出集中, 两处引用同一份, 避免口径漂移。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Optional

DEFAULT_SHIP_DAYS = 30   # 工厂默认工期(天); 备注预定发货日距今 > 此 = 太早别做 = 远期

URGENCY_LABELS = {
    "overdue": "已超期",
    "critical": "非常紧急",
    "urgent": "紧急",
    "normal": "正常安排",
    "remote": "远期单",
}

# 远期关键字 (备注/生产备注/买家留言/商家备注 任一含即远期)
REMOTE_KW = (
    "远期", "远期单", "走远期", "改远期", "转远期", "改为远期", "设为远期",
    "等通知", "等客户通知", "待客户通知", "通知后", "通知再发", "通知再做", "客户通知", "待通知", "等客户",
    "收到通知", "随时通知", "等确认", "等客户确认", "待客户确认", "等客户确定", "待客户确定", "确认后再", "确认再发", "等消息", "待消息",
    "暂不发", "暂不生产", "暂不制作", "先不发", "先不做", "先别发", "先别做", "先放", "先压着",
    "押后", "暂缓", "缓发", "缓一缓", "延后发", "延期发", "延迟发", "推迟发", "晚点发", "迟点发",
    "延后发货", "延期发货", "延迟发货", "推迟发货", "晚点发货", "迟点发货", "稍后发货", "晚些发货",
    "装修好", "装修完", "房子好", "房子装好", "新房", "入住前", "还没装修", "房子还没",
    "别提前", "不要提前", "别太早", "不要太早",
)

# 已经开工不等于已经获准发货。像“延迟发货，发货前通知 / 开始制作”表示
# 工厂可以继续制作，但成品必须等客户通知后再发。这个信号必须独立于
# is_activated()，否则“开始制作”会把整单从远期挂起解除后错误落入“直接发货”。
WAIT_SHIPPING_NOTICE_KW = (
    "发货前通知", "发货前联系", "发货前告知", "发货前沟通",
    "发货先通知", "发货先联系",
    "通知后发货", "通知后再发", "等通知发货", "待通知发货",
    "收到通知再发", "收到通知发货", "确认后发货", "确认后再发",
    "暂不发货", "先不发货", "先别发货", "不要先发货",
    "延后发货", "延期发货", "延迟发货", "推迟发货",
    "晚点发货", "迟点发货", "稍后发货", "晚些发货",
)
WAIT_SHIPPING_NOTICE_NEGATIVE_KW = (
    "无需通知直接发货", "不用通知直接发货", "不需通知直接发货",
    "不需要通知直接发货", "无需联系直接发货", "不用联系直接发货",
)
# 普通远期单的激活关键字 (客户已通知/该做了 → 解除远期)。
# 客户延期单使用更严格的“开始制作”铁证，见 is_customer_delay_activated()。
ACTIVATE_KW = (
    "开始制作", "现在制作", "立即制作", "马上制作", "可以制作", "安排制作",
    "开始生产", "可以生产", "安排生产", "投产", "上生产", "排产",
    "现在做", "可以做了", "开始做",
    "现在发货", "可以发货", "已通知",
)
# 激活词前若紧跟 等/待/延/迟/缓/不/别 等前缀 → 远期/否定语境, 不算激活
_NOT_ACT_PRE = ("等", "待", "收到", "随时", "暂", "先", "不", "别", "勿", "没", "未", "无",
                "延", "迟", "缓", "晚", "推", "停", "慢")


def order_text(o) -> str:
    """订单四个备注字段拼一起 (备注/生产备注/买家留言/商家备注)。"""
    return " ".join(t for t in (
        getattr(o, "remark", None), getattr(o, "production_note", None),
        getattr(o, "buyer_message", None), getattr(o, "seller_memo", None),
    ) if t)


def shipping_month(o) -> str:
    """Literal month, never coerced to a day or an automatic release date."""
    value = str(getattr(o, "customer_shipping_month", None) or "")
    return value if re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", value) else ""


def platform_shipping_hold(o) -> bool:
    text = str(getattr(o, "platform_remark_tags", None) or "")
    for term in ("延迟等通知", "延期", "延迟发货", "等通知", "待通知", "暂不发货"):
        for match in re.finditer(re.escape(term), text):
            if not any(w in text[max(0, match.start()-4):match.start()] for w in ("取消", "无需", "不用", "不再")):
                return True
    return False


# 日期只和同一备注中紧邻的开工动作绑定，不能把发货日当开工日。
_START_ACTION = (
    r"(?:开始|安排|可以|允许|正式|通知工厂|通知)?(?:制作|生产|做货|开工|投产|排产|制单|开料|下料|上生产|加工|施工)"
    r"|开始做|安排做|可以做了?|再做|开做|下单给工厂|下工厂单"
)
_DAY = (r"(?<![\d.])(?:(?:\d{4}[年./-])?\d{1,2}[月./-]\d{1,2}[日号]?|"
        r"(?:下个?月)?\d{1,2}[日号]|明天|后天|大后天|\d{1,3}天后)(?!\d)")
_START_AT = re.compile(
    rf"(?P<before>{_DAY})(?P<later>以后|之后|后)?(?P<separator>起|当天|到时|[，,:：])?(?:才|再|方可|可以|正式|给工厂|通知工厂|安排|工厂|允许|给客户){{0,4}}"
    rf"(?:{_START_ACTION})"
    rf"|(?:{_START_ACTION})(?:(?:时间|日期|日)(?:定于|推迟到|改为|安排在|定在|为|是|从|在|[:：])?|定于|推迟到|改为|安排在|定在|为|是|从|在|[:：])"
    rf"(?P<after>{_DAY})(?![日号]|再?发|出货|送货|交货)"
)
_CONDITIONAL_START = re.compile(
    rf"(?:等|待)(?:客户|买家|用户|我方)?(?:通知|确认|同意)(?:后|以后|之后)?(?:才|再|方可)?(?:{_START_ACTION})"
    rf"|收到(?:客户|买家|用户|我方)?(?:通知|确认|同意)(?:后|以后|之后)(?:才|再|方可)?(?:{_START_ACTION})"
    rf"|(?:暂不|不要|不可|不能|不允许|禁止|先不|先别|未通知|未开始|暂缓|推迟|延后|延期|延迟)(?:再|安排)?(?:{_START_ACTION})"
    rf"|(?:下个月|下月|下周|下星期|年后|春节后|过年后|(?<!\d)月(?:底|初|中))(?:才|再)?(?:{_START_ACTION})"
)


def _calendar_day(raw: str, base: date) -> date:
    if raw in ("明天", "后天", "大后天"):
        return base + timedelta(days={"明天": 1, "后天": 2, "大后天": 3}[raw])
    if raw.endswith("天后"):
        return base + timedelta(days=int(raw[:-2]))
    parts = [int(v) for v in re.findall(r"\d+", raw)]
    if len(parts) == 3:
        return date(*parts)
    if len(parts) == 2:
        month, day = parts
        return date(base.year + ((month, day) < (base.month, base.day)), month, day)
    month = base.month + (raw.startswith("下") or parts[0] < base.day)
    return date(base.year + (month > 12), 1 if month > 12 else month, parts[0])


@lru_cache(maxsize=2048)
def _start_plan(text: str, base: date | None, today: date) -> tuple[date | None, bool]:
    """只缓存解析结果，每次判断重新取当天。冲突、无效或仍需通知的日期不自动放行。"""
    dates = set()
    compact = re.sub(r"[ \t\u3000]+", "", text)
    for match in _CONDITIONAL_START.finditer(compact):
        if not re.search(r"(?:取消|无需|不用|不再|不需要)$", compact[:match.start()]):
            return None, True
    # “月底”等没有具体日期的要求，月份未过不能当成今天开工。
    for match in re.finditer(rf"(?<!\d)(\d{{1,2}})月(底|初|中|上旬|下旬|中旬)(?:再|才)?(?:{_START_ACTION})", compact):
        if not base or not 1 <= int(match[1]) <= 12:
            return None, True
        month = int(match[1])
        # 未过该时段前不提前开工。已过去的模糊时段沿用原有的明确激活词判断。
        last_day = {"初": 10, "上旬": 10, "中": 20, "中旬": 20}.get(match[2], 31)
        if (base.year + (month < base.month), month, last_day) >= (today.year, today.month, today.day):
            return None, True
    if re.search(rf"(?:确认后|通知后|通知再)(?:才|再|方可)?(?:{_START_ACTION})", compact):
        return None, True
    for m in _START_AT.finditer(compact):
        raw = m["before"] or m["after"]
        # “延迟发货，1月20日，开始制作”中的日期属于前面的发货安排。
        if m["separator"] in ("，", ",") and re.search(
                r"(?:发货|出货|送货|交货)[，,：:]?(?:预约|定于|推迟到)?$", compact[:m.start()]):
            continue
        if not base and not re.match(r"\d{4}[年./-]", raw):
            return None, True
        if re.search(r"(?:取消|未确认|待确认|暂定|预计|不要|不能|不在|暂缓|暂停|暂不|等通知|待通知|等客户通知|确认后|通知后|通知再)$", compact[:m.start()]):
            return None, True
        try:
            start = _calendar_day(raw, base)
            if m["later"]:
                start += timedelta(days=1)
            dates.add(start)
        except (ValueError, OverflowError):
            return None, True
    if dates and re.search(r"(?:等|待)(?:客户|买家)?(?:通知|确认)(?!发货|再发|后发|出货|送货)", compact):
        return None, True
    return (next(iter(dates)), False) if len(dates) == 1 else (None, bool(dates))


def _production_text(o) -> str:
    # 不跨字段拼日期和动作，例如生产备注写交期，商家备注单独授权开始制作。
    return "\n".join(str(getattr(o, k, None) or "") for k in
                     ("remark", "production_note", "buyer_message", "seller_memo"))


def _dated_start(o, today=None) -> bool | None:
    """None 沿用原规则，False 挂起，True 到达指定开工日。"""
    base = getattr(o, "order_date", None) or getattr(o, "created_at", None)
    if isinstance(base, datetime):
        base = base.date()
    today = today or date.today()
    start, blocked = _start_plan(_production_text(o), base, today)
    if blocked:
        return False
    # 如仍标有“等通知”，单独的“可以做”不足以解锁旧挂起状态。
    if start and platform_production_hold(o) and not _activation_keyword(
            _production_text(o), production_only=True):
        return False
    return today >= start if start else None


def production_stop_requested(o, *, today=None) -> bool:
    """An explicit production stop wins over an older start note."""
    if _dated_start(o, today) is False:
        return True
    text = order_text(o)
    for term in (
        "暂停生产", "停止生产", "暂不制作", "暂不生产", "先不做", "先别做",
        "等通知再制单", "等通知再制作",
    ):
        for match in re.finditer(re.escape(term), text):
            if not any(w in text[max(0, match.start()-4):match.start()]
                       for w in ("取消", "无需", "不用", "不再")):
                return True
    return False


def platform_production_hold(o) -> bool:
    """Waiting for notice is not permission to start a new factory order.

    A shipping-only tag such as 延迟发货 does not stop confirmed production.
    Platform tags never supply an activation signal.
    """
    text = str(getattr(o, "platform_remark_tags", None) or "")
    for term in ("等通知", "待通知", "通知再做", "暂不制作", "暂不生产", "暂停生产"):
        for match in re.finditer(re.escape(term), text):
            if not any(w in text[max(0, match.start()-6):match.start()]
                       for w in ("取消", "无需", "不用", "不再", "不需要")):
                return True
    return False


def month_preserves_production(o) -> bool:
    """An independently confirmed existing factory identity, NOT the month itself."""
    return bool(shipping_month(o) and getattr(o, "customer_shipping_preserve_production", False)
        and getattr(o, "factory_no", None) and not getattr(o, "is_remote_ship", False)
        and not any(k in order_text(o) for k in ("暂停生产", "停止生产", "暂不制作", "暂不生产", "先不做")))


def shipping_delay_label(o) -> str:
    month = shipping_month(o)
    if month:
        year, number = month.split("-")
        return f"用户确认：延期至{year}年{int(number)}月发货（具体日待确认）"
    if platform_shipping_hold(o):
        return "平台标签提示延期，发货前等确认"
    return ""


def has_shipping_delay(o) -> bool:
    return bool(shipping_month(o) or platform_shipping_hold(o) or getattr(o, "is_customer_delayed", False))


def is_activated_text(text: Optional[str], *, production_only: bool = False, order_date=None, today=None) -> bool:
    """文本是否含【无否定前缀】的激活词。"""
    if not text:
        return False
    if isinstance(order_date, datetime):
        order_date = order_date.date()
    start, blocked = _start_plan(text, order_date, today or date.today())
    if blocked:
        return False
    if start:
        return (today or date.today()) >= start
    return _activation_keyword(text, production_only=production_only)


def _activation_keyword(text, *, production_only):
    for k in ACTIVATE_KW:
        if production_only and k in ("现在发货", "可以发货", "已通知"):
            continue
        i = text.find(k)
        while i != -1:
            if not any(w in text[max(0, i - 2):i] for w in _NOT_ACT_PRE):
                return True
            i = text.find(k, i + 1)
    return False


def is_activated(o, *, today=None) -> bool:
    """明确的开工日期未到、等待确认或暂停制作时，不激活。"""
    if production_stop_requested(o, today=today):
        return False
    if bool(getattr(o, "is_customer_delayed", False)):
        return is_customer_delay_activated(o, today=today)
    return production_activation(o, today=today, production_only=platform_production_hold(o))


def production_activation(o, *, today=None, production_only=True) -> bool:
    scheduled = _dated_start(o, today)
    if scheduled is not None:
        return scheduled
    return _activation_keyword(_production_text(o), production_only=production_only)


def is_customer_delay_activated(o, *, today=None) -> bool:
    """客户延期单只有明确开工日已到或备注明确写“开始制作”才解除挂起。

    “可以制作”“预计发货日”“制作好后通风”等都不能替代客户已通知开工的
    明确信号，避免尚未要求发货的订单因日期临近被算成非常紧急。
    """
    if production_stop_requested(o, today=today):
        return False
    # Month confirmation only postpones shipping, not production or factory identity.
    if shipping_month(o):
        return month_preserves_production(o)
    if _dated_start(o, today) is True:
        return True
    text = order_text(o)
    i = text.find("开始制作")
    while i != -1:
        if not any(w in text[max(0, i - 2):i] for w in _NOT_ACT_PRE):
            return True
        i = text.find("开始制作", i + 1)
    return False


def has_remote_keyword(o) -> bool:
    """订单备注是否含远期关键字 (装修好/等通知/暂不发…)。"""
    return any(k in order_text(o) for k in REMOTE_KW)


def waits_for_shipping_notice(o) -> bool:
    """是否允许制作、但发货前仍必须等客户通知。

    该判断只控制发货安排，不参与是否开工/是否分配工厂号。显式的“无需通知
    直接发货”可以解除旧备注，普通“开始制作”只解除生产挂起，不能解除发货门。
    """
    if shipping_month(o) or platform_shipping_hold(o):
        return True
    text = "".join(order_text(o).split())
    if any(k in text for k in WAIT_SHIPPING_NOTICE_NEGATIVE_KW):
        return False
    return any(k in text for k in WAIT_SHIPPING_NOTICE_KW)


def is_remote(o, *, today=None) -> bool:
    """是否远期挂起单 = (手动远期 或 备注远期词) 且【未被激活】。激活优先级最高。
    远期挂起单: 不生成/不推工厂下单图、不占工厂单号 —— 等激活后再以新号推 (用户 2026-07-08)。"""
    if production_stop_requested(o, today=today):
        return True
    if month_preserves_production(o):
        return False
    if is_activated(o, today=today):
        return False
    if bool(getattr(o, "is_remote_ship", False)):
        return True
    # 客户延期默认挂起；只有明确“开始制作”才会被上面的 is_activated 解除。
    if bool(getattr(o, "is_customer_delayed", False)):
        return True
    return platform_production_hold(o) or has_remote_keyword(o)


def factory_label(o) -> str:
    """"工厂下单号"列的统一显示 (用户 2026-07-09): 正式单=`畔色N单`; 远期单=`远期单N`(内部序号);
    两者都没有=空。远期单不占工厂号, 只发 remote_seq；当前远期身份优先于待清退的旧 factory_no。"""
    # 状态纠偏与旧工厂号清退之间可能有短暂窗口；远期身份优先，避免飞书继续
    # 把尚未开工的客户延期单显示成正式工厂单。
    if is_remote(o):
        rseq = getattr(o, "remote_seq", None)
        return f"远期单{rseq}" if rseq else "远期单"
    fno = getattr(o, "factory_no", None)
    if fno:
        return f"畔色{fno}单"
    # remote_seq 是挂起阶段的历史内部编号。订单已被“开始制作”激活后，
    # 在正式工厂号尚未分配的短暂窗口内不得继续显示成远期单。
    rseq = getattr(o, "remote_seq", None)
    if rseq and not is_activated(o):
        return f"远期单{rseq}"
    return ""


def parse_resume_date(text: Optional[str], order_date, today) -> Optional[date]:
    """备注解析预定发货日 (『X月X日(以后/再)发』/『X日发』/『N天后发』) → date; 取不到 None。
    与 api/orders.py factory_production 同一套正则集中于此, 避免口径漂移 (用户 2026-07-09 统一)。"""
    if not text:
        return None
    by, bm = (order_date.year, order_date.month) if order_date else (today.year, today.month)
    m = re.search(r"(?<!\d)((?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)\s*(?:以?后|再|左右)?\s*发", text)
    if m:
        try:
            return _calendar_day(m[1], order_date or date(by, 1, 1))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})\s*[日号]\s*(?:以?后|之?后|左右|再)?\s*发", text)
    if m:
        try:
            d = date(by, bm, int(m.group(1)))
            if order_date and d < order_date:   # 该日早于下单 → 顺延下月
                d = date(by + (1 if bm == 12 else 0), 1 if bm == 12 else bm + 1, int(m.group(1)))
            return d
        except ValueError:
            return None
    m = re.search(r"(\d{1,3})\s*天\s*[后之]?\s*(?:再)?\s*发", text)
    if m and order_date:
        try:
            return order_date + timedelta(days=int(m.group(1)))
        except (ValueError, OverflowError):
            return None
    return None


def is_factory_remote(o, today=None, ship_days: int = DEFAULT_SHIP_DAYS) -> bool:
    """工厂看板口径的『远期挂起』(比 is_remote 多了【日期式延期】, 如"8月1日发货"):
    未激活 且 (手动远期 / (无人工截止时)备注预定发货日距今 > 工期 / 关键词远期)。
    与 api/orders.py factory_production 的 st=='remote' 级联完全一致 (用户 2026-07-09 统一)。"""
    if production_stop_requested(o, today=today):
        return True
    if month_preserves_production(o):
        return False
    if is_activated(o, today=today):
        return False
    if getattr(o, "is_remote_ship", False):
        return True
    if getattr(o, "is_customer_delayed", False):
        return True    # 未写“开始制作”的客户延期单默认挂起
    if platform_production_hold(o):
        return True
    if getattr(o, "ship_deadline", None):
        return False   # 人工设了发货截止 → 倒计时, 不算远期
    today = today or date.today()
    rdate = parse_resume_date(order_text(o), getattr(o, "order_date", None), today)
    if rdate is not None:
        return (rdate - today).days > ship_days   # 发货日太远 = 太早别做 = 远期
    return has_remote_keyword(o)


def urgency_by_days(days: Optional[int]) -> str:
    """剩余交期天数 → 工厂制作单紧急度。"""
    if days is None:
        return "normal"
    if days < 0:
        return "overdue"
    if days <= 5:
        return "critical"
    if days <= 11:
        return "urgent"
    return "normal"


def factory_schedule(o, *, today=None, ship_days: int = DEFAULT_SHIP_DAYS) -> dict:
    """计算工厂制作单的唯一交期口径，供 ERP 看板、飞书和导出共同调用。

    返回 original_deadline / effective_deadline / days_left / urgency /
    urgency_label / remote_resume_date。该函数只读，不修改订单。
    """
    today = today or date.today()
    base = getattr(o, "order_date", None)
    manual_deadline = getattr(o, "ship_deadline", None)
    original_deadline = manual_deadline or (
        base + timedelta(days=ship_days) if base else None
    )
    text = order_text(o)
    resume_date = parse_resume_date(text, base, today)

    if is_remote(o, today=today) and (production_stop_requested(o, today=today) or platform_production_hold(o)
                        or shipping_month(o) or platform_shipping_hold(o)):
        effective, days_left, urgency = None, None, "remote"
    elif shipping_month(o) or platform_shipping_hold(o):
        # Shipping-only hold: do not present an old daily deadline or stop production.
        effective, days_left, urgency = None, None, "normal"
    elif bool(getattr(o, "is_customer_delayed", False)) and not is_customer_delay_activated(o, today=today):
        effective, days_left, urgency = None, None, "remote"
    elif bool(getattr(o, "is_customer_delayed", False)):
        effective = getattr(o, "customer_delay_deadline", None)
        days_left = (effective - today).days if effective else None
        urgency = urgency_by_days(days_left)
    elif is_activated(o, today=today):
        effective = resume_date or (
            base + timedelta(days=ship_days) if base else None
        )
        days_left = (effective - today).days if effective else None
        urgency = urgency_by_days(days_left)
    elif bool(getattr(o, "is_remote_ship", False)):
        effective, days_left, urgency = None, None, "remote"
    elif manual_deadline:
        effective = manual_deadline
        days_left = (effective - today).days
        urgency = urgency_by_days(days_left)
    elif resume_date is not None:
        effective = resume_date
        days_left = (effective - today).days
        urgency = "remote" if days_left > ship_days else urgency_by_days(days_left)
    elif has_remote_keyword(o):
        effective, days_left, urgency = None, None, "remote"
    else:
        effective = base + timedelta(days=ship_days) if base else None
        days_left = (effective - today).days if effective else None
        urgency = urgency_by_days(days_left)

    return {
        "original_deadline": original_deadline,
        "effective_deadline": effective,
        "days_left": days_left,
        "urgency": urgency,
        "urgency_label": URGENCY_LABELS[urgency],
        "remote_resume_date": resume_date,
    }
