"""Daily customer service inbox. Only redacted facts, never raw chats."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text

from app.models.customer_followup import Followup, FollowupDay
from app.models.order import Order, OrderDetail
from app.models.customer_history import ChatCustomer, ChatOrder
from app.models.import_file import ImportedFile
from app.services.order_line_delivery_service import line_is_fully_refunded
from app.services import customer_deepseek, import_storage, order_flags
from app.services.order_line_delivery_service import audit_sent_line_content, is_master_summary_line

CN = timezone(timedelta(hours=8))
ACTIONS = {
    "notify": "补发货备注", "quote": "补报价", "drawing": "发图确认", "reply": "答复客户", "aftercare": "处理售后",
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


def last_shift_day(now=None):
    """Lock the latest finished shift at 23:30 Shanghai time, even for a midnight catch-up."""
    local = now.astimezone(CN) if now is not None else datetime.now(CN)
    return (local - timedelta(hours=23, minutes=30)).date()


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
    scenario: Literal["standard_install", "return_visit", "special_install",
                      "notice_missing", "notice_present", "other"] | None = None
    evidence: Literal["promise", "request", "unfinished", "risk", "answered", "inquiry", "resolved"]
    progress: Literal["pending", "conditional", "completed", "withdrawn", "waiting_customer"]
    summary: str = Field(min_length=4, max_length=240)
    order_no: str | None = Field(default=None, pattern=r"^[0-9]{12,24}$")
    due: date | None = None

    @model_validator(mode="after")
    def check(self):
        if (self.evidence in ("resolved", "answered")) != (self.progress in ("completed", "withdrawn")):
            raise ValueError("inconsistent_resolution")
        if self.action not in ACTIONS or PRIVATE.search(self.summary) or not self.alias.endswith(self.peer[:4]):
            raise ValueError("invalid_action_or_private_data")
        if self.scenario in ("standard_install", "return_visit", "special_install") and self.action != "install":
            raise ValueError("wrong_install_action")
        if (self.scenario in ("notice_missing", "notice_present")) != (self.action == "notify"):
            raise ValueError("check_shipping_note_first")
        if self.scenario == "return_visit" and self.progress == "conditional":
            self.progress = "pending"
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
                or (self.events and not self.messages) or self.day > last_shift_day()):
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


def has_shipping_notice(order):
    if not order:
        return False
    for field in ("remark", "seller_memo", "production_note", "platform_remark_tags"):
        for clause in re.split(r"[。；;\n]", getattr(order, field, None) or ""):
            words = re.sub(r"\s+", "", clause)
            if re.search(r"不用|无需|取消|不再|不必|不要|未备注|未通知|不需要|无须|是否|[?？]", words):
                continue
            if re.search(r"通知延迟发货|延迟等通知|等(?:客户)?通知(?:再)?发货|发货前(?:请|务必|一定要)?(?:提前|先)?(?:电话)?(?:通知|联系)(?:客户|买家|收件人)?|先(?:联系|通知)(?:客户|买家)?再发货", words):
                return True
    return False


def allowed(fact, order):
    """An order alone never turns a risk, routine check or question into work."""
    if fact.get("scenario") in ("standard_install", "notice_present"):
        return False
    if fact["action"] == "notify" and (fact.get("scenario") != "notice_missing" or has_shipping_notice(order)):
        return False
    return (fact.get("evidence") in ("request", "promise")
            and fact.get("progress") in ("pending", "conditional")
            and (fact["action"] != "spec" or order is not None)
            and not GUESS.search(fact["summary"])
            and not re.search(r"^(?:例行|日常|跟踪一下|核实是否|检查是否|等客户(?:通知|回复|提供)|等待客户)", fact["summary"]))


def route(db, events):
    """Only controlled labels leave ERP. No quotes, names, IDs, amounts or free text."""
    defaults = {"drawing": "设计", "aftercare": "售后", "pickup": "售后", "replacement": "售后",
                "refund": "售后", "delivery": "物流", "install": "物流", "spec": "跟单", "change": "跟单"}
    if not events:
        return [], "无需分派"
    try:
        key = customer_deepseek.configured_key(db)
        decisions = []
        for start in range(0, len(events), 50):
            entries = [[ACTIONS[e.action], e.evidence, [w for w in VOCAB if w in e.summary]]
                       for e in events[start:start+50]]
            batch = customer_deepseek.complete(
                key, '根据家具客服事项分组，依序返回 {"groups":["客服"]}。每项选客服、设计、物流、售后或跟单。'
                '报价由客服，画图由设计，改规格由跟单，补件由售后。',
                entries, limit=1500, timeout=20,
            )["groups"]
            if not isinstance(batch, list) or len(batch) != len(entries) or any(x not in ROLES for x in batch):
                raise ValueError("invalid routing")
            decisions.extend(batch)
        return decisions, customer_deepseek.MODEL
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
        if e.evidence in ("promise", "request", "resolved", "answered"):
            latest[task_key(e)] = e
    linked = linked_orders(db, {e.order_no for e in latest.values() if e.order_no})
    visible = [e for e in latest.values() if allowed(e.model_dump(), linked.get(e.order_no))]
    roles, model = route(db, visible)
    by_key = {task_key(e): role for e, role in zip(visible, roles)}
    for k, e in latest.items():
        row = db.scalar(select(Followup).where(Followup.key == k).with_for_update())
        if row and (row.day, row.fact["at"]) >= (packet.day, e.at):
            continue
        if e.evidence in ("resolved", "answered") or e.progress == "waiting_customer":
            if row and row.state in ("open", "waiting"):
                row.actions = [*row.actions, {"previous": row.fact, "day": row.day.isoformat()}]
                dismissed = e.progress in ("withdrawn", "waiting_customer")
                record(row, "dismissed" if dismissed else "done", "后续对话核对")
                row.day = packet.day
                row.fact = dict(row.fact, outcome=e.summary, at=e.at)
            continue
        if k not in by_key:
            continue
        fact = e.model_dump(mode="json")
        fact["group"] = by_key.get(k, "跟单")
        if row:
            if row.state in ("done", "dismissed") and row.fact["summary"] == fact["summary"] and row.fact["due"] == fact["due"]:
                continue
            row.actions = [*row.actions, {"previous": row.fact, "day": row.day.isoformat()}]
        else:
            row = Followup(key=k)
            db.add(row)
        row.day, row.employee, row.fact = packet.day, packet.employee, fact
        record(row, "waiting" if e.progress == "conditional" else "open", "客服日报")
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
    now = datetime.now(CN)
    through = last_shift_day(now)
    for offset in range(7, -1, -1):
        day = now.date() - timedelta(days=offset)
        if day > through:
            continue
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


def visible_rows(db, *, open_only=False, start=None, end=None):
    clause = Followup.day <= last_shift_day()
    if open_only:
        clause = clause & (Followup.state == "open")
    if start and end:
        clause = clause & Followup.day.between(start, end)
    rows = db.scalars(select(Followup).where(clause).order_by(
        Followup.day.desc(), Followup.key)).all()
    orders = linked_orders(db, {x.fact["order_no"] for x in rows if x.fact.get("order_no")})
    for row in rows:
        order = orders.get(row.fact.get("order_no"))
        if (not open_only and row.state != "open") or allowed(row.fact, order):
            yield row, order


def verified_peer(row):
    f = row.fact
    peer = f.get("peer")
    if peer and sha256(f"431991266/{peer}/{f.get('order_no') or '-'}/{f['topic']}".encode()).hexdigest() == row.key:
        return peer
    return None


def verified_sheet_bytes(archive):
    try:
        data = import_storage.read(archive.stored_path)
    except OSError:
        return None
    if sha256(data).hexdigest() != archive.file_hash:
        return None
    if data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return data
    return None


def sheet_links(db, entries):
    """Require the exact shop, unambiguous labelled chat order, current child and sent archive."""
    numbers = {o.order_no for row, o in entries if o and verified_peer(row)
               and row.fact.get("order_no") == o.order_no and eligible_order(o)
               and not order_flags.is_remote(o, today=today())}
    if not numbers:
        return {}
    owners = {}
    labelled = set()
    for ref in db.scalars(select(ChatOrder).where(ChatOrder.number.in_(numbers))):
        owners.setdefault(ref.number, set()).add(ref.peer)
        if ref.evidence == "label":
            labelled.add(ref.number)
    verified = {o.order_no for row, o in entries if o and o.order_no in labelled
                and owners.get(o.order_no) == {verified_peer(row)}}
    if not verified:
        return {}
    lines = {}
    for line in db.scalars(select(OrderDetail).where(
            OrderDetail.order_no.in_(verified), OrderDetail.factory_delivery_state == "sent",
            OrderDetail.factory_no.is_not(None))):
        if (not line.sub_order_no or not line.factory_delivery_message_id or not line.factory_no
                or line.line_status == "cancelled" or is_master_summary_line(db, line)
                or line_is_fully_refunded(line, db)):
            continue
        sub = str(line.sub_order_no)
        lines[sub] = None if sub in lines else line
    if not lines:
        return {}
    files = db.scalars(select(ImportedFile).where(
        ImportedFile.kind.in_(("order_sheet_sent", "order_sheet_void")),
        ImportedFile.row_summary["sub_order_no"].as_string().in_(list(lines))).order_by(ImportedFile.id))
    latest = {str(f.row_summary["sub_order_no"]): f for f in files}
    result = {}
    for sub, file in latest.items():
        line, meta = lines[sub], file.row_summary
        if (line is None or file.kind != "order_sheet_sent" or not file.file_hash or meta.get("delivery_superseded")
                or meta.get("recall_verified") or meta.get("pushed") is not True or meta.get("line_delivery") is not True
                or str(meta.get("order_no")) != line.order_no or str(meta.get("line_id")) != str(line.id)
                or str(meta.get("factory_no_at_render")) != str(line.factory_no)):
            continue
        # Preserve legacy sent images with exact identity. Do not link a v2 image after SKU/qty changed.
        if audit_sent_line_content([line], {sub: file})["mismatches"] or not verified_sheet_bytes(file):
            continue
        peer, = owners[line.order_no]
        result.setdefault((peer, line.order_no), []).append({"number":line.factory_no, "id":file.id})
    return result


def board(db, *, include_sheets=False, start=None, end=None):
    now = datetime.now(CN)
    through = last_shift_day(now)
    query = select(FollowupDay).where(FollowupDay.day <= through).order_by(FollowupDay.day.desc())
    if start and end:
        query = query.where(FollowupDay.day.between(start, end))
    reports = db.scalars(query).all()
    tasks = []
    entries = list(visible_rows(db, start=start, end=end))
    peers = {verified_peer(row) for row, _ in entries} - {None}
    names = {c.peer:c.nickname for c in db.scalars(select(ChatCustomer).where(ChatCustomer.peer.in_(peers)))}
    sheets = sheet_links(db, entries) if include_sheets else {}
    for row, order in entries:
        peer = verified_peer(row)
        f = row.fact
        tasks.append(dict(key=row.key, revision=row.revision, state=row.state, employee=row.employee,
                          day=row.day, nickname=names.get(peer), peer=peer,
                          sheets=sheets.get((peer, order.order_no), []) if order else [],
                          sheet_check=bool(include_sheets and row.state == "open" and f["action"] in ("spec", "change")
                                           and not (order and sheets.get((peer, order.order_no)))),
                          at=f["at"], action=ACTIONS[f["action"]],
                          group=f["group"], summary=f["summary"], outcome=f.get("outcome"), due=f["due"],
                          order_no=order.order_no if order else None, order_status=order.status if order else None,
                          last_update=row.actions[-1]))
    return {"today": now.date(), "yesterday": now.date()-timedelta(days=1), "through": through,
            "reports": [dict(day=r.day, model=r.model, **r.coverage) for r in reports], "tasks": tasks}
