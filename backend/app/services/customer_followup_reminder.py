"""One morning card per Shanghai day, independently of Windows collection and AI availability."""
from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
import os
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.models.customer_followup import FollowupDay
from app.models.settings import SystemSetting
from app.services import customer_followup as followup, feishu_client, settings_service

FACTORY_NAME = "畔色系统群"
BOARD = "http://192.168.31.21:8200/customer-followup"
PREFIX = "customer_followup_card:"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def digest(db, day):
    yesterday = day - timedelta(days=1)
    employee = "tb697331180593" if yesterday.weekday() == 5 else "鹭鸶"
    report = db.scalar(select(FollowupDay).where(
        FollowupDay.day == yesterday, FollowupDay.employee == employee))
    ready = bool(report and report.coverage.get("inspected") == report.coverage.get("conversations")
                 and report.coverage.get("inspected") is not None)
    entries = [entry for entry in followup.visible_rows(db, open_only=True) if entry[0].day <= yesterday]
    sheets = followup.sheet_links(db, entries)
    counts, numbers = Counter(), {}
    overdue = due = new = unmatched = 0
    for row, order in entries:
        action = followup.ACTIONS[row.fact["action"]]
        counts[action] += 1
        new += int(row.day == yesterday)
        when = row.fact.get("due")
        overdue += int(bool(when and when < day.isoformat()))
        due += int(when == day.isoformat())
        refs = sheets.get((followup.verified_peer(row), order.order_no), []) if order else []
        if refs:
            numbers.setdefault(action, set()).update(x["number"] for x in refs)
        elif row.fact["action"] in {"spec", "change"}:
            unmatched += 1

    title = f"{day.month}月{day.day}日 · 客服待办"
    if ready:
        title += f" {len(entries)} 项"
        lines = [f"昨日涉及 {new} 项，往日未结 {len(entries) - new} 项"] if entries else ["暂无待处理事项"]
    else:
        title += " · 昨日日报未收到"
        lines = [f"仅列已登记的 {len(entries)} 项，昨日待办尚未核全。"]
    if due or overdue:
        lines.append(f"今天到期 {due} 项，已逾期 {overdue} 项")
    for action, count in counts.most_common():
        ids = sorted(numbers.get(action, set()))
        label = "、".join(f"畔色{n}单" for n in ids[:6])
        if len(ids) > 6:
            label += f"等{len(ids)}单"
        lines.append(f"{action} × {count}" + ("　" + label if label else ""))
    if unmatched:
        lines.append(f"规格或变更有 {unmatched} 项未匹配有效制单图，请核对。")
    # Never embed customer text, identifiers, private image URLs or issue production instructions.
    card = {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "orange" if not ready or overdue or unmatched else "blue",
                   "title": {"tag": "plain_text", "content": title}},
        "elements": [
            {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
            {"tag": "action", "actions": [
                {"tag": "button", "type": "primary", "text": {"tag": "plain_text",
                 "content": "查看待办和制单图"}, "url": BOARD}]},
        ],
    }
    return card, {"report_ready": ready, "open": len(entries), "linked": sum(bool(v) for v in sheets.values())}


def _failed(reason):
    return {"_run_status": "fail", "_error": reason}


def _message_ok(db, mid, chat):
    items = feishu_client._req(db, "GET", feishu_client._BASE + "/im/v1/messages/" + mid).get("items") or []
    return any(item.get("message_id") == mid and item.get("chat_id") == chat
               and item.get("msg_type") == "interactive" and item.get("deleted") is False for item in items)


def _save(db, row, value):
    row.value_plain = _json(value)
    db.commit()


def remind(db, *, now=None):
    """Dedicated scheduler transaction. Never re-create a card after an uncertain POST."""
    now = (now or datetime.now(followup.CN)).astimezone(followup.CN)
    if os.environ.get("PANSE_DISABLE_NOTIFY") or not 10 <= now.hour < 21:
        return {"state": "quiet"}
    day = now.date()
    chat = settings_service.get(db, "feishu_push_chat_id", env_fallback=False)
    if not chat or chat == settings_service.get(db, "feishu_alert_chat_id", env_fallback=False):
        return _failed("未核实独立制单图群")
    key = PREFIX + day.isoformat()
    row = db.scalar(select(SystemSetting).where(SystemSetting.key == key).with_for_update())
    previous = json.loads(row.value_plain) if row else {}
    target = _hash(chat)
    if row and (previous.get("target") != target or not previous.get("mid")):
        return _failed("原发送结果或群配置待核，不另发")
    card, summary = digest(db, day)
    fingerprint = _hash(_json(card))
    mid = previous.get("mid")
    if previous.get("state") == "verified" and previous.get("hash") == fingerprint:
        return dict(summary, state="unchanged")
    try:
        group = feishu_client._req(db, "GET", feishu_client._BASE + "/im/v1/chats/" + chat)
        if group.get("name") != FACTORY_NAME:
            return _failed("制单图群名称与核验记录不符")
        if mid:
            if not _message_ok(db, mid, chat):
                return _failed("原提醒已撤回或无法核实，不另发")
            if previous["hash"] != fingerprint:
                # Same destination and idempotent replacement; a late report never creates a second post.
                feishu_client.patch_card(db, mid, card)
                if not _message_ok(db, mid, chat):
                    return _failed("原提醒更新后未核实")
            _save(db, row, dict(previous, state="verified", hash=fingerprint))
            return dict(summary, state="updated" if previous["hash"] != fingerprint else "verified")
        uid = str(uuid5(NAMESPACE_URL, "panse/" + key))
        receipt = {"target": target, "hash": fingerprint, "state": "sending", "uuid": uid}
        row = SystemSetting(key=key, is_secret=False, description="客服待办日提醒回执")
        db.add(row)
        # The unique key is committed before the network call, including across scheduler restarts.
        from sqlalchemy.exc import IntegrityError
        try:
            _save(db, row, receipt)
        except IntegrityError:
            db.rollback()
            return {"state": "claimed"}
        result = feishu_client._req(db, "POST", feishu_client._BASE + "/im/v1/messages?receive_id_type=chat_id",
                                    json={"receive_id": chat, "msg_type": "interactive",
                                          "content": _json(card), "uuid": uid})
        mid = result.get("message_id")
        if not mid:
            return _failed("未取得客服提醒回执，不重复发送")
        receipt.update(mid=mid, state="checking")
        _save(db, row, receipt)
        if not _message_ok(db, mid, chat):
            return _failed("客服提醒未核实，保留原回执")
        _save(db, row, dict(receipt, state="verified"))
        return dict(summary, state="verified")
    except feishu_client.FeishuError:
        return _failed("飞书客服提醒请求未核实，请检查当天回执")
