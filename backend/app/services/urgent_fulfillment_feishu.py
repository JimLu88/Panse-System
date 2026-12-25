"""Daily urgent-order snapshots in a separate table of the existing factory base.

Only this table is written. Unknown creates are reconciled by key, never replayed.
"""
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import threading
import uuid

from sqlalchemy import select, text

from app.models.settings import SystemSetting
from app.services import feishu_client as fc, settings_service as settings
from app.services import factory_dispatch_feishu_service as factory, notify_service
from app.services.urgent_note_highlights import note_signal

ENABLED_KEY = "urgent_fulfillment_feishu_enabled"
STATE_KEY = "urgent_fulfillment_feishu_v1"
TABLE_NAME = "紧急订单（每日）"
FIELDS = [(n, 1) for n in (
    "工厂下单号", "统计日期", "紧急程度", "商品名称", "SKU规格", "目标日期",
    "跟进事项", "提醒原因", "清单状态", "订单号", "子订单号", "记录键", "更新时间",
    "退款提示", "备注时间要求",
)] + [("剩余天数", 2), ("工厂下单图", 17), ("备注提醒", 3)]
# Bitable native colored tags, matching the factory table's established palette.
COLOR_RED, COLOR_YELLOW, COLOR_NEUTRAL = 44, 24, 10
TAG_FIELDS = {"紧急程度", "目标日期", "备注提醒"}
_LOCK = threading.Lock()
_PG_LOCK = 726112601


def _load(db):
    return json.loads(settings.get(db, STATE_KEY, env_fallback=False) or "{}")


def _save(db, state):
    settings.set_value(db, STATE_KEY, json.dumps(state, ensure_ascii=False))
    db.commit()


@contextmanager
def _lock(db, *, wait=False):
    if not _LOCK.acquire(timeout=120 if wait else 0):
        raise RuntimeError("紧急订单表正在同步")
    try:
        if db.bind.dialect.name != "postgresql":
            yield
        else:
            # Hold a dedicated connection: commits of durable intents must not
            # release the lock or return its session to the connection pool.
            with db.bind.connect() as conn:
                if wait:
                    conn.execute(text("SET LOCAL lock_timeout = '120s'"))
                    conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _PG_LOCK})
                elif not conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": _PG_LOCK}):
                    raise RuntimeError("紧急订单表正在其他进程同步")
                try:
                    yield
                finally:
                    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _PG_LOCK})
    finally:
        _LOCK.release()


def _text(value):
    if isinstance(value, list):
        return "".join(str(v.get("text", "")) if isinstance(v, dict) else str(v) for v in value)
    return str(value or "")


def _tables(db, token):
    result, cursor, seen = [], None, set()
    for _ in range(100):
        data = fc._req(db, "GET", fc._BASE + f"/bitable/v1/apps/{token}/tables",
                       params={"page_size": 100, **({"page_token": cursor} if cursor else {})})
        result.extend(data.get("items", []))
        if data.get("has_more") is False:
            return result
        cursor = data.get("page_token")
        if not cursor or cursor in seen:
            raise RuntimeError("紧急订单表目录未完整读取")
        seen.add(cursor)
    raise RuntimeError("紧急订单表目录页数超限")


def _ensure_table(db, token, state):
    tables = _tables(db, token)
    if state.get("app_token") and state["app_token"] != token:
        raise RuntimeError("工厂表绑定已变化，请核对紧急订单表")
    if state.get("table_id"):
        matched = [t for t in tables if t["table_id"] == state["table_id"] and t["name"] == TABLE_NAME]
    else:
        matched = [t for t in tables if t["name"] == TABLE_NAME]
    if len(matched) > 1:
        raise RuntimeError("存在同名紧急订单表，请核对")
    if matched and not state.get("table_id") and not state.get("table_create_pending"):
        raise RuntimeError("已有同名表但无本程序创建记录，不接管已有表")
    if not matched:
        if state.get("table_id") or state.get("table_create_pending"):
            raise RuntimeError("紧急订单表创建结果待核对，禁止重复创建")
        state.update(app_token=token, table_create_pending=True)
        _save(db, state)
        fc._req(db, "POST", fc._BASE + f"/bitable/v1/apps/{token}/tables",
                json={"table": {"name": TABLE_NAME, "default_view_name": "每日紧急清单",
                                 "fields": [{"field_name": n, "type": t} for n, t in FIELDS]}})
        matched = [t for t in _tables(db, token) if t["name"] == TABLE_NAME]
        if len(matched) != 1:
            raise RuntimeError("紧急订单表创建后未核实")
    table = matched[0]["table_id"]
    fields = {f["field_name"]: f["type"] for f in fc.list_table_fields(db, token, table)}
    # Only the explicitly owned urgent table may receive this additive field.
    # A timed-out creation is read back next time, never blindly repeated.
    if "工厂下单图" not in fields and state.get("table_id") == table:
        if state.get("image_field_pending"):
            raise RuntimeError("紧急表图片列创建结果待核对，不重复创建")
        state["image_field_pending"] = True
        _save(db, state)
        fc.create_field(db, token, table, "工厂下单图", 17)
        fields = {f["field_name"]: f["type"] for f in fc.list_table_fields(db, token, table)}
    for name, kind in [("备注时间要求", 1), ("备注提醒", 3)]:
        if name not in fields and state.get("table_id") == table:
            pending_key = "field_pending:" + name
            if state.get(pending_key):
                raise RuntimeError("紧急表备注列创建结果待核对，不重复创建")
            state[pending_key] = True
            _save(db, state)
            fc.create_field(db, token, table, name, kind)
            fields = {f["field_name"]: f["type"] for f in fc.list_table_fields(db, token, table)}
        if fields.get(name) == kind:
            state.pop("field_pending:" + name, None)
    if any(fields.get(n) not in ({1, 3} if n in TAG_FIELDS else {t}) for n, t in FIELDS):
        raise RuntimeError("紧急订单表字段不匹配，不覆盖已有表结构")
    state.pop("image_field_pending", None)
    state.update(app_token=token, table_id=table, table_create_pending=False)
    _save(db, state)
    return table


def build_rows(rows, source, day, updated_at):
    grouped = {}
    for record in source:
        fields = record["fields"]
        grouped.setdefault(_text(fields.get("订单号")), []).append(fields)
    result = {}
    for row in rows:
        order = row["order_no"]
        children = set(row.get("sub_order_nos", []))
        originals = [f for f in grouped.get(order, [])
                     if not children or _text(f.get("子订单号")) in children]
        def joined(name):
            return "；".join(dict.fromkeys(_text(f.get(name)) for f in originals if f.get(name)))
        days = row["days"]
        urgency = ("逾期" if days is not None and days < 0 else
                   "非常紧急" if days is not None and days <= 5 else "紧急")
        if row["action"] == "核实交期":
            urgency = "交期待核实"
        note_level, note_excerpt = note_signal(
            [row.get("note_excerpt", ""), joined("订单备注")], date.fromisoformat(day))
        if row.get("note_level") == "red":
            note_level = "red"
        if note_level == "red" and urgency not in ("逾期", "交期待核实"):
            urgency = "非常紧急"
        elif note_level and (days is None or days > 11) and urgency != "交期待核实":
            urgency = "时间要求待核实"
        key = f"{day}:{order}"
        result[key] = {
            "工厂下单号": row["label"], "统计日期": day, "紧急程度": urgency,
            "商品名称": joined("商品名称") or "尚未匹配工厂表，请核实",
            "SKU规格": joined("SKU规格"), "目标日期": row["due"] or "待核实",
            "跟进事项": row["action"] if originals else "核实订单状态及工厂下单记录",
            "提醒原因": row["reason"], "清单状态": "待跟进",
            "订单号": order, "子订单号": "、".join(sorted(children)), "记录键": key,
            "更新时间": updated_at, "退款提示": row.get("refund_note", ""),
            "剩余天数": days,
            "备注提醒": ("非常紧急 / 请优先核实" if note_level == "red" else
                         "有时间要求 / 请核实" if note_level else ""),
            "备注时间要求": (("🔴 " if note_level == "red" else "🟡 ") + note_excerpt
                            if note_excerpt else ""),
        }
        correction = joined("订单提醒")
        if "收件地址待核" in correction or "收件信息已变更" in correction:
            result[key]["跟进事项"] = ("地址待核，禁止发货" if "收件地址待核" in correction
                                   else "停用旧图，按工厂表核对最新收件信息") + "；" + result[key]["跟进事项"]
        attachments = _attachments([image for original in originals
                                    for image in factory._remote_attachment_value(original)])
        if attachments:
            result[key]["工厂下单图"] = attachments
    return result


def _attachments(value):
    return list({item["file_token"]: {"file_token": item["file_token"]}
                 for item in (value or [])
                 if isinstance(item, dict) and item.get("file_token")}.values())


def _index(records):
    result = {}
    for r in records:
        key = _text(r["fields"].get("记录键"))
        if not key or key in result:
            raise RuntimeError("紧急订单表存在空白或重复记录键，请核对")
        result[key] = r
    return result


def _same(actual, expected):
    return all(({x["file_token"] for x in _attachments(actual.get(k))} ==
                {x["file_token"] for x in _attachments(v)} if k == "工厂下单图" else
                _number_equal(actual.get(k), v) if k == "剩余天数" else _text(actual.get(k)) == _text(v))
               for k, v in expected.items())


def _number_equal(actual, expected):
    # Bitable Number fields read back as decimal strings, including zero and
    # negative days. Empty is distinct from zero; no rounding hides a mismatch.
    if expected is None:
        return actual is None or actual == ""
    if isinstance(actual, bool) or actual is None or actual == "":
        return False
    try:
        number = Decimal(str(actual))
        return number.is_finite() and number == Decimal(str(expected))
    except (InvalidOperation, ValueError):
        return False


def _tag_color(name, value, today):
    if name == "紧急程度":
        return COLOR_RED if value in ("逾期", "非常紧急") else COLOR_YELLOW
    if name == "备注提醒":
        return COLOR_RED if value.startswith("非常紧急") else COLOR_YELLOW
    try:
        days = (date.fromisoformat(value) - today).days
    except ValueError:
        return COLOR_YELLOW
    return COLOR_RED if days <= 5 else COLOR_YELLOW if days <= 11 else COLOR_NEUTRAL


def _ensure_colors(db, token, table, current, expected, day):
    """Only owned presentation fields; preserve option IDs and every old value."""
    fields = {f["field_name"]: f for f in fc.list_table_fields(db, token, table)}
    converted = []
    for name in sorted(TAG_FIELDS):
        field = fields[name]
        if field["type"] not in (1, 3):
            raise RuntimeError("紧急表颜色字段类型冲突：" + name)
        options = [dict(o) for o in (field.get("property") or {}).get("options", [])]
        by_name = {o["name"]: o for o in options}
        values = {_text(r["fields"].get(name)) for r in current.values()}
        values.update(_text(f.get(name)) for f in expected.values())
        for value in sorted(values - {""}):
            if value not in by_name:
                option = {"name": value}
                options.append(option)
                by_name[value] = option
        for option in options:
            option["color"] = _tag_color(name, option["name"], date.fromisoformat(day))
        if field["type"] == 3 and options == (field.get("property") or {}).get("options", []):
            continue
        prop = dict(field.get("property") or {}) if field["type"] == 3 else {}
        prop["options"] = options
        fc.update_field(db, token, table, field["field_id"], field_name=name,
                        field_type=3, property_=prop, ui_type="SingleSelect")
        verified = next(f for f in fc.list_table_fields(db, token, table) if f["field_name"] == name)
        actual = {o["name"]: o.get("color") for o in (verified.get("property") or {}).get("options", [])}
        if verified["type"] != 3 or any(actual.get(o["name"]) != o["color"] for o in options):
            raise RuntimeError("紧急表颜色设置回读不一致：" + name)
        if field["type"] == 1:
            converted.append(name)
    if converted:
        readback = _index(fc.list_records(db, token, table))
        if set(readback) != set(current) or any(
            not _same(readback[k]["fields"], {n: r["fields"].get(n) for n in converted})
            for k, r in current.items()
        ):
            raise RuntimeError("紧急表文字转颜色标签后值不一致，停止同步")


def _view_filter(fields, day, history=False):
    # Use text equality, not "contains" (and never a relative client timezone).
    op = "isNot" if history else "is"
    return {"conjunction": "or" if history else "and", "conditions": [
        {"field_id": fields[name], "field_type": 1, "operator": op,
         "value": json.dumps([value], ensure_ascii=False)}
        for name, value in (("统计日期", day), ("清单状态", "待跟进"))]}


def _filter_signature(info):
    if not info or info.get("condition_omitted"):
        return None
    return (info.get("conjunction"), sorted(
        (c["field_id"], c["operator"], json.loads(c["value"])) for c in info["conditions"]))


def _publish_views(db, token, table, state, day, active_ids):
    base = fc._BASE + f"/bitable/v1/apps/{token}/tables/{table}"
    def views():
        data = fc._req(db, "GET", base + "/views", params={"page_size": 100})
        if data.get("has_more"):
            raise RuntimeError("紧急表视图目录不完整")
        return data["items"]

    directory = views()
    current = state.get("current_view_id")
    if not current and len(directory) == 1 and directory[0]["view_type"] == "grid":
        current = state["current_view_id"] = directory[0]["view_id"]
        _save(db, state)
    if not current or not directory or directory[0]["view_id"] != current:
        raise RuntimeError("紧急订单原默认视图变化，不接管其他视图")
    fields = {f["field_name"]: f["field_id"] for f in fc.list_table_fields(db, token, table)}
    name = "历史快照"
    history = state.get("history_view_id")
    if not history:
        matches = [v for v in directory if v["view_name"] == name]
        if not matches and not state.get("history_pending"):
            state["history_pending"] = True
            _save(db, state)
            fc._req(db, "POST", base + "/views", json={"view_name": name, "view_type": "grid"})
            directory = views()
            matches = [v for v in directory if v["view_name"] == name]
        if len(matches) != 1 or not state.get("history_pending") or matches[0]["view_type"] != "grid":
            raise RuntimeError("历史视图创建待确认，不重复新建")
        history = state["history_view_id"] = matches[0]["view_id"]
        state.pop("history_pending")
        _save(db, state)
    if history == current or history not in {v["view_id"] for v in directory}:
        raise RuntimeError("历史视图身份变化")
    for vid in (history, current):
        path = base + "/views/" + vid
        def read():
            view = fc._req(db, "GET", path)["view"]
            if view["view_id"] != vid or view["view_type"] != "grid":
                raise RuntimeError("紧急表视图类型变化")
            return view.get("property") or {}
        props = read()
        wanted = _view_filter(fields, day, vid == history)
        actual = props.get("filter_info")
        if _filter_signature(actual) != _filter_signature(wanted):
            previous = state.get("view_day") or state.get("last_date") or day
            allowed = {previous, state.get("filter_intent", {}).get(vid, previous)}
            if actual and not any(_filter_signature(actual) == _filter_signature(
                    _view_filter(fields, prior, vid == history)) for prior in allowed):
                raise RuntimeError("紧急表已有其他筛选，不覆盖人工设置")
            patch = {"filter_info": wanted}
            if "hidden_fields" in props:
                patch["hidden_fields"] = props["hidden_fields"]
            state.setdefault("filter_intent", {})[vid] = day
            _save(db, state)
            fc._req(db, "PATCH", path, json={"property": patch})
            saved = read()
            if (_filter_signature(saved.get("filter_info")) != _filter_signature(wanted)
                    or set(saved.get("hidden_fields") or []) != set(props.get("hidden_fields") or [])):
                raise RuntimeError("紧急表视图筛选或隐藏列回读不一致")
    # Read the original view, not just its filter metadata.
    visible = set()
    params = {"page_size": 500, "view_id": current}
    for _ in range(100):
        page = fc._req(db, "GET", base + "/records", params=params)
        ids = [r["record_id"] for r in page.get("items") or []]
        if visible.intersection(ids) or len(set(ids)) != len(ids):
            raise RuntimeError("紧急清单视图回读重复")
        visible.update(ids)
        if page.get("has_more") is False:
            if visible == active_ids and page.get("total", len(visible)) == len(visible):
                state.pop("filter_intent", None)
                state["view_day"] = day
                return current
            break
        if not ids or not page.get("page_token"):
            break
        params["page_token"] = page["page_token"]
    raise RuntimeError("紧急清单实际可见订单不一致，暂不通知")


def _reports_ready(db, snapshot, day):
    """A newer incomplete pull must not borrow the preceding batch's success."""
    from app.models.import_file import ImportedFile
    from app.services import agent_ingest_service as agent
    batch = snapshot.get("taobao_orders_complete_batch_id")
    business_day = snapshot.get("taobao_orders_complete_business_date")
    recent = db.scalars(select(ImportedFile.row_summary).where(
        ImportedFile.kind == "taobao").order_by(ImportedFile.id.desc()).limit(32))
    for summary in recent:
        if not isinstance(summary, dict):
            continue
        candidate = summary.get("automation_batch_id")
        if not candidate and summary.get("agent_status") == "pending_password":
            return False
        if not candidate or not (str(candidate).startswith("orders-") or
                                 summary.get("agent_report_role") in ("shipping", "orders", "sales_detail")):
            continue
        # A late recovery for an older business day does not supersede a
        # verified newer pull. Same-day attempts require their own receipt.
        if candidate != batch:
            parts = str(candidate).split("-")
            if (business_day and len(parts) >= 3 and parts[0] == "orders" and
                    len(parts[1]) == 8 and parts[1].isdigit() and parts[1] < business_day.replace("-", "")):
                continue
            return False
        break
    if not batch:
        return not snapshot.get("taobao_orders_complete_artifacts")
    return bool(business_day and business_day <= day and agent.order_data_fresh(
        db, on=date.fromisoformat(business_day), not_before_hour=0))


class _IncompletePull(RuntimeError):
    pass


def _current_images(db, fields, existing, source, previous):
    order = fields["订单号"]
    active = set(fields["子订单号"].split("、")) - {""}
    prior = set(_text(existing.get("子订单号")).split("、")) - {""}
    retired = prior - active if active else set()
    by_child = {}
    retained = factory._remote_attachment_value(existing)
    if fields.get("跟进事项", "").startswith(("地址待核", "停用旧图")):
        retained = factory.retain_unrelated_attachments(db, existing, order)
    for r in source:
        row = r["fields"]
        if _text(row.get("订单号")) == order:
            child = _text(row.get("子订单号"))
            by_child.setdefault(child, set()).update(
                _digest(x["file_token"]) for x in factory._remote_attachment_value(row))
    # Only remove from this projection. A shared token is never exclusive.
    dropped, keep = set(), set()
    for child in set(by_child) | set(previous):
        tokens = set(previous.get(child, [])) | by_child.get(child, set())
        (dropped if child in retired else keep).update(tokens)
    exclusive = dropped - keep
    images = _attachments([x for x in retained if _digest(x["file_token"]) not in exclusive]
                          + fields.get("工厂下单图", []))
    if images or (retained and exclusive):
        fields["工厂下单图"] = images
    return {child: sorted(by_child.get(child) or previous.get(child, [])) for child in active}


def _source(db, day):
    from app.services import fulfillment_deadlines as deadlines
    from app.services.agent_ingest_service import KEY_STATE
    snapshot = json.loads(settings.get(db, KEY_STATE, env_fallback=False) or "{}")
    if not _reports_ready(db, snapshot, day):
        raise _IncompletePull("淘宝三份报表未完成，保留原清单")
    receipt = [snapshot.get(k) for k in ("taobao_orders_complete", "taobao_orders_complete_batch_id",
                                        "taobao_orders_complete_business_date")]
    rows = deadlines.pending_orders(db, date.fromisoformat(day))
    if not rows and db.scalar(select(deadlines.Order.id).limit(1)) is None:
        raise RuntimeError("ERP订单源为空，保留上次清单")
    image_versions = [(k, str(v)) for k, v in db.execute(
        select(SystemSetting.key, SystemSetting.updated_at).where(
            SystemSetting.key.in_([factory.IMAGE_CACHE_KEY, factory.IMAGE_BINDINGS_KEY])
        ).order_by(SystemSetting.key))]
    return rows, _digest([day, receipt, rows, image_versions])


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def sync_daily(db, rows=None, *, now=None, notify=True, changes_only=False):
    if settings.get(db, ENABLED_KEY, env_fallback=False) != "1":
        return {"status": "disabled"}
    if __import__("os").environ.get("PANSE_DISABLE_NOTIFY"):
        return {"status": "test_disabled"}
    from app.services import fulfillment_deadlines as deadlines, agent_ingest_service
    stamp = (now or datetime.now(deadlines._BEIJING)).astimezone(deadlines._BEIJING)
    notify = notify and (stamp.hour, stamp.minute) == (9, 10)
    with _lock(db, wait=notify):
        day = stamp.date().isoformat()
        state = _load(db)
        if (state.get("last_date") or "") > day:
            raise RuntimeError("旧日期任务不能覆盖新清单")
        if changes_only and (agent_ingest_service.is_running() or
                             (stamp.hour == 9 and 5 <= stamp.minute <= 11)):
            return {"status": "deferred"}
        db.expire_all()
        if notify and agent_ingest_service.is_running():
            raise _IncompletePull("淘宝报表正在导入，保留上次清单")
        try:
            fresh, version = _source(db, day)
        except _IncompletePull:
            if not changes_only:
                raise
            return {"status": "waiting_for_reports"}
        if rows is not None and rows != fresh:
            raise RuntimeError("传入清单与当前订单不一致")
        if (changes_only and state.get("source_digest") == version and
                state.get("view_day") == day and not state.get("refresh_pending")
                and not state.get("pending_rows")):
            return {"status": "unchanged", "orders": len(fresh)}
        def check():
            db.expire_all()
            if ((not now and datetime.now(deadlines._BEIJING).date() != stamp.date())
                    or _source(db, day)[1] != version):
                raise RuntimeError("订单在刷新中变化，保留断点待静默刷新")
        deadlines._refresh_alert(db, fresh)
        state["refresh_pending"] = True
        _save(db, state)
        return _sync(db, fresh, day, stamp.strftime("%Y-%m-%d %H:%M"),
                     notify=notify,
                     version=version, check=check)


def _sync(db, rows, day, updated_at, *, notify=True, version=None, check=lambda: None):
    token = settings.get(db, factory.APP_TOKEN_KEY, env_fallback=False) or factory.DEFAULT_APP_TOKEN
    factory_table = settings.get(db, factory.TABLE_ID_KEY, env_fallback=False) or factory.DEFAULT_TABLE_ID
    chat = notify_service.get_alert_chat_id(db) if notify else None
    if notify and not chat:
        raise RuntimeError("未配置ERP提醒群")
    state = _load(db)
    table = _ensure_table(db, token, state)
    if table == factory_table:
        raise RuntimeError("紧急表不得覆盖工厂原表")
    base = fc._BASE + f"/bitable/v1/apps/{token}/tables/{table}/records"
    current = _index(fc.list_records(db, token, table))
    if len(current) < state.get("verified_size", state.get("last_count", 0)):
        raise RuntimeError("紧急表记录意外减少，暂停写入")
    for key, record in current.items():
        remote = record["fields"]
        if key != _text(remote.get("统计日期")) + ":" + _text(remote.get("订单号")) or key[:10] > day:
            raise RuntimeError("紧急表日期、订单与记录键不符或有未来行")
    pending = set(state.get("pending_rows", [])) - current.keys()
    if pending:
        raise RuntimeError("紧急订单行创建结果未知，需核对原记录，不重复新增")
    state["pending_rows"] = []
    source = fc.list_records(db, token, factory_table)
    expected = build_rows(rows, source, day, updated_at)
    if len(expected) != len(rows) or any(not row["order_no"] for row in rows):
        raise RuntimeError("紧急订单主单编号缺失或重复")
    if rows and not source:
        raise RuntimeError("工厂来源未读取，保留原清单")
    check()
    _ensure_colors(db, token, table, current, expected, day)
    active_keys = set(expected)
    # Only update descriptive fields if their last projected value is still
    # present. Never replace an employee edit or clear an image on source loss.
    owned = {}
    for key, fields in expected.items():
        owned[key] = {}
        for name in ("商品名称", "SKU规格", "跟进事项", "提醒原因", "备注时间要求"):
            digest = _digest(fields[name])
            if key in current:
                old = _text(current[key]["fields"].get(name))
                previous = state.get("descriptions", {}).get(key, {}).get(name)
                if not previous and name in ("商品名称", "SKU规格") and _text(
                        current[key]["fields"].get("子订单号")) != fields["子订单号"]:
                    previous = _digest(old)
                if (old != fields[name] and (previous != _digest(old) if previous else bool(old))
                        and not (name == "跟进事项" and fields[name].startswith(("地址待核", "停用旧图")))):
                    fields.pop(name)
                    if previous:
                        owned[key][name] = previous
                    continue
            owned[key][name] = digest
    image_owners = {key: _current_images(db, fields, current.get(key, {}).get("fields", {}),
                                         source, state.get("image_owners", {}).get(key, {}))
                    for key, fields in expected.items()}
    # Same-day rows that leave the active set are retained with an explicit
    # status; previous days and any employee-added columns remain untouched.
    for key, record in current.items():
        if _text(record["fields"].get("统计日期")) == day and key not in expected:
            expected[key] = {"清单状态": "已退出今日清单", "更新时间": updated_at}
    creates = [{"fields": f} for k, f in expected.items() if k not in current]
    for start in range(0, len(creates), 500):
        check()
        chunk = creates[start:start + 500]
        state["pending_rows"] = [r["fields"]["记录键"] for r in chunk]
        _save(db, state)
        # Deliberately bypass batch_create_records' fallback-on-timeout.
        fc._req(db, "POST", base + "/batch_create", json={"records": chunk})
        readback = _index(fc.list_records(db, token, table))
        if any(k not in readback or not _same(readback[k]["fields"], expected[k]) for k in state["pending_rows"]):
            raise RuntimeError("紧急订单新增行未全部核实")
        state["pending_rows"] = []
        _save(db, state)
    updates = []
    for key in current.keys() & expected.keys():
        actual, fields = current[key]["fields"], expected[key]
        diff = {n: v for n, v in fields.items() if n != "更新时间" and not _same(actual, {n: v})}
        if diff:
            updates.append({"record_id": current[key]["record_id"], "fields": {**diff, "更新时间": updated_at}})
        else:
            fields.pop("更新时间", None)
    for start in range(0, len(updates), 500):
        check()
        fc._req(db, "POST", base + "/batch_update", json={"records": updates[start:start + 500]})
    verified = _index(fc.list_records(db, token, table))
    if (not current.keys() <= verified.keys() or
            any(k not in verified or not _same(verified[k]["fields"], f) for k, f in expected.items())):
        raise RuntimeError("紧急订单表回读不一致，暂不发群通知")
    check()
    view = _publish_views(db, token, table, state, day, {verified[k]["record_id"] for k in active_keys})
    check()
    url = f"https://feishu.cn/base/{token}?table={table}&view={view}"
    state.update(last_date=day, last_count=len(rows), url=url, verified_size=len(verified),
                 descriptions=owned, image_owners=image_owners, source_digest=version, refresh_pending=False)
    _save(db, state)
    if not notify:
        return {"status": "verified", "orders": len(rows), "date": day, "url": url, "table_id": table}
    notice_key = f"urgent_fulfillment_notice:{day}:{table}:{chat}"
    other = db.scalar(select(SystemSetting.key).where(
        SystemSetting.key.startswith(f"urgent_fulfillment_notice:{day}:", autoescape=True),
        SystemSetting.key != notice_key).limit(1))
    if other:
        return {"status": "notice_already_attempted", "orders": len(rows), "date": day, "url": url}
    notice = json.loads(settings.get(db, notice_key, env_fallback=False) or "{}")
    if not notice:
        notice = {"status": "sending", "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, notice_key))}
        settings.set_value(db, notice_key, json.dumps(notice))
        db.commit()
        message = f"紧急订单清单 · {day}\n待跟进 {len(rows)} 单。请在表内查看，后续更新以表格为准。\n{url}"
        response = fc._req(db, "POST", fc._BASE + "/im/v1/messages?receive_id_type=chat_id",
                           json={"receive_id": chat, "msg_type": "text", "uuid": notice["uuid"],
                                 "content": json.dumps({"text": message}, ensure_ascii=False)})
        if not response.get("message_id"):
            raise RuntimeError("紧急订单表已更新，群消息送达未知，不重复发送")
        notice.update(status="sent", message_id=response["message_id"])
        settings.set_value(db, notice_key, json.dumps(notice))
        db.commit()
    elif notice.get("status") != "sent":
        raise RuntimeError("紧急订单表已更新，原群消息送达待核对，不重复发送")
    return {"status": "verified", "orders": len(rows), "date": day, "url": url,
            "message_id": notice["message_id"], "table_id": table}
