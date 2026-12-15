"""Daily customer service inbox. Only redacted facts, never raw chats."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text

from app.models.customer_followup import Followup, FollowupDay
from app.models.order import Order
from app.services import ai_provider, settings_service

CN = timezone(timedelta(hours=8))
ACTIONS = {
    "quote": "补报价", "drawing": "发图确认", "reply": "答复客户", "aftercare": "处理售后",
    "replacement": "补寄跟进", "pickup": "安排取件", "delivery": "核实发货", "install": "联系安装",
    "refund": "跟进退差", "spec": "核对制单规格", "hold": "暂缓安排", "change": "确认变更",
}
ROLES = ["客服", "设计", "物流", "售后", "跟单"]
VOCAB = "补寄 补发 退货 运费 破损 开裂 取件 售后 玻璃 缺件 上门 物流 安装 改期 发货 送货 单号 收货 预约 通知 轨道 图纸 尺寸 颜色 材质 定制 开槽 确认图 报价 退款 退差".split()
PRIVATE = re.compile(r"https?://|@|\d{7,}|(?:电话|地址|收件人|密码|口令)\s*[:：]|[\r\n]")
GUESS = re.compile(
    r"(?:可能|疑似|担心|防止|或许|恐怕).{0,10}(?:做错|下错|发错|有误|不对|弄错|出错|错了|搞错)"
    r"|(?:规格|尺寸|颜色|型号|材质).{0,5}(?:风险|不一致|疑点|有误|不符|偏差)"
)


def today():
    return datetime.now(CN).date()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Event(Strict):
    peer: str = Field(pattern=r"^[0-9a-f]{64}$")
    alias: str = Field(pattern=r"^[\w-]{1,3}\*{2,4}[0-9a-f]{4}$")
    topic: str = Field(pattern=r"^[a-z0-9_-]{1,48}$")
    at: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    action: str
    evidence: Literal["promise", "request", "unfinished", "risk", "answered", "inquiry", "resolved"]
    summary: str = Field(min_length=4, max_length=240)
    order_no: str | None = Field(default=None, pattern=r"^[0-9]{12,24}$")
    due: date | None = None

    @model_validator(mode="after")
    def check(self):
        if self.action not in ACTIONS or PRIVATE.search(self.summary) or not self.alias.endswith(self.peer[:4]):
            raise ValueError("invalid_action_or_private_data")
        return self


class Packet(Strict):
    schema_version: Literal[1]
    shop: Literal["畔色木作"]
    employee: str = Field(pattern=r"^[\w-]{1,32}$")
    day: date
    conversations: int = Field(ge=0, le=5000)
    inspected: int = Field(ge=0, le=5000)
    messages: int = Field(ge=0, le=500000)
    hidden: int = Field(ge=0)
    images: int = Field(ge=0)
    events: list[Event] = Field(max_length=500)

    @model_validator(mode="after")
    def check(self):
        if (self.inspected != self.conversations or self.images + self.hidden > self.messages
                or len({e.peer for e in self.events}) > self.inspected
                or (self.events and not self.messages) or self.day >= today()):
            raise ValueError("incomplete_or_invalid_inventory")
        return self


def task_key(e):
    return sha256(f"431991266/{e.peer}/{e.order_no or '-'}/{e.topic}".encode()).hexdigest()


def eligible_order(o):
    return (o.platform == "淘宝" and o.shop in {"畔色木作", "畔色店"} and not o.is_refill
            and o.status in {"paid", "production", "shipped", "signed", "completed"}
            and o.paid_amount is not None and o.paid_amount > 0
            and not (o.platform_field_state or {}).get("shipping_only"))


def linked_orders(db, numbers):
    return {o.order_no: o for o in db.scalars(select(Order).where(Order.order_no.in_(numbers)))
            if eligible_order(o)} if numbers else {}


def allowed(fact, order):
    if fact["evidence"] in ("answered", "inquiry", "resolved"):
        return False
    if fact["action"] == "spec" or fact["evidence"] == "risk" or GUESS.search(fact["summary"]):
        return bool(order and order.status in ("paid", "production"))
    return fact["evidence"] in ("promise", "request", "unfinished")


def route(db, events):
    """Only controlled labels leave ERP. No quotes, names, IDs, amounts or free text."""
    defaults = {"drawing": "设计", "aftercare": "售后", "pickup": "售后", "replacement": "售后",
                "refund": "售后", "delivery": "物流", "install": "物流", "spec": "跟单", "change": "跟单"}
    if not events:
        return [], "无需分派"
    try:
        provider = ai_provider.build_provider(settings_service.get_ai_config(db, "diagnose"))
        decisions = []
        for start in range(0, len(events), 50):
            entries = [[ACTIONS[e.action], e.evidence, [w for w in VOCAB if w in e.summary]]
                       for e in events[start:start+50]]
            answer = provider.chat(
                system="你做家具客服派单。根据每行事项与标签，按原序每项选一个负责组：客服、设计、物流、售后、跟单。"
                       "只返回同长度的JSON字符串数组，不要解释。报价由客服，画图由设计，改规格由跟单，补件由售后。",
                user=json.dumps(entries, ensure_ascii=False), max_tokens=1500)
            batch = json.loads(answer.text.strip().strip(chr(96)).removeprefix("json").strip())
            if not isinstance(batch, list) or len(batch) != len(entries) or any(x not in ROLES for x in batch):
                raise ValueError("invalid routing")
            decisions.extend(batch)
        return decisions, provider.model[:96]
    except Exception:
        return [defaults.get(e.action, "客服") for e in events], "规则分派（AI 未返回有效结果）"


def record(row, state, actor):
    row.revision = (row.revision or 0) + 1
    row.state = state
    row.actions = [*(row.actions or []), {"at": datetime.now(CN).isoformat(), "actor": actor,
                                         "state": state, "revision": row.revision}]


def ingest(db, packet, digest):
    key = f"{packet.day.isoformat()}-{packet.employee}"
    existing = db.get(FollowupDay, key)
    if existing:
        if existing.digest != digest:
            raise ValueError("day_already_received_with_different_content")
        return False
    latest = {}
    for e in sorted(packet.events, key=lambda e: e.at):
        if e.evidence not in ("inquiry", "answered"):
            if not e.order_no and e.evidence != "resolved" and not allowed(e.model_dump(), None):
                continue
            latest[task_key(e)] = e
    linked = linked_orders(db, {e.order_no for e in latest.values() if e.order_no})
    visible = [e for e in latest.values() if allowed(e.model_dump(), linked.get(e.order_no))]
    roles, model = route(db, visible)
    by_key = {task_key(e): role for e, role in zip(visible, roles)}
    for k, e in latest.items():
        row = db.scalar(select(Followup).where(Followup.key == k).with_for_update())
        if row and (row.day, row.fact["at"]) >= (packet.day, e.at):
            continue
        if e.evidence == "resolved":
            if row and row.state == "open":
                record(row, "done", "后续明确办结")
                row.day = packet.day
                row.fact = dict(row.fact, outcome=e.summary, at=e.at)
            continue
        if k not in by_key and not e.order_no:
            continue
        fact = e.model_dump(mode="json", exclude={"peer"})
        fact["group"] = by_key.get(k, "跟单")
        if row:
            if row.state != "open" and row.fact["summary"] == fact["summary"] and row.fact["due"] == fact["due"]:
                continue
            row.actions = [*row.actions, {"previous": row.fact, "day": row.day.isoformat()}]
        else:
            row = Followup(key=k)
            db.add(row)
        row.day, row.employee, row.fact = packet.day, packet.employee, fact
        record(row, "open", "客服日报")
    db.add(FollowupDay(key=key, day=packet.day, employee=packet.employee, digest=digest,
                       coverage=packet.model_dump(mode="json", exclude={"events", "day"}), model=model))
    db.flush()
    return True


def scan_inbox(db):
    """One immutable envelope per employee/day. Retry missed closed days only."""
    folder = Path(os.environ.get("AGENT_OUTPUT_DIR", "/app/agent_output")) / "customer-followup"
    if db.get_bind().dialect.name == "postgresql":
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(431991266, 165)")):
            return {"busy": True}
    errors, imported = [], 0
    for offset in range(7, 0, -1):
        day = today() - timedelta(days=offset)
        for file in sorted(folder.glob(f"{day}-*.json"))[:30]:
            try:
                if file.is_symlink() or not file.is_file() or file.stat().st_size > 1000000:
                    raise ValueError("bad_file")
                data = file.read_bytes()
                digest = sha256(data).hexdigest()
                saved = db.get(FollowupDay, file.stem)
                if saved and saved.digest == digest:
                    continue
                packet = Packet.model_validate_json(data)
                if file.stem != f"{packet.day}-{packet.employee}":
                    raise ValueError("wrong_day")
                with db.begin_nested():
                    changed = ingest(db, packet, digest)
                imported += int(changed)
            except (OSError, ValueError):
                errors.append(str(day))
    result = {"imported": imported, "invalid_days": sorted(set(errors))}
    if errors:
        result.update(_run_status="fail", _error="客服日报校验未通过，请检查日期和完整性")
    return result


def visible_rows(db, *, open_only=False):
    clause = Followup.state == "open"
    if not open_only:
        clause = clause | (Followup.day >= today() - timedelta(days=30))
    rows = db.scalars(select(Followup).where(clause).order_by(
        Followup.day.desc(), Followup.key)).all()
    orders = linked_orders(db, {x.fact["order_no"] for x in rows if x.fact.get("order_no")})
    for row in rows:
        order = orders.get(row.fact.get("order_no"))
        if allowed(row.fact, order):
            yield row, order


def board(db):
    reports = db.scalars(select(FollowupDay).order_by(FollowupDay.day.desc()).limit(31)).all()
    tasks = []
    for row, order in visible_rows(db):
        f = row.fact
        tasks.append(dict(key=row.key, revision=row.revision, state=row.state, employee=row.employee,
                          day=row.day, alias=f["alias"], at=f["at"], action=ACTIONS[f["action"]],
                          group=f["group"], summary=f["summary"], outcome=f.get("outcome"), due=f["due"],
                          order_no=order.order_no if order else None, order_status=order.status if order else None,
                          last_update=row.actions[-1]))
    return {"today": today(), "yesterday": today()-timedelta(days=1),
            "reports": [dict(day=r.day, model=r.model, **r.coverage) for r in reports], "tasks": tasks}
