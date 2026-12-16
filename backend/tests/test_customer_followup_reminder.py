from datetime import datetime, time, timedelta
from hashlib import sha256
import json

import pytest
from sqlalchemy import select

from app.models.customer_history import ChatCustomer, ChatOrder
from app.models.import_file import ImportedFile
from app.models.order import Order, OrderDetail
from app.models.settings import SystemSetting
from app.services import customer_followup as s, customer_followup_reminder as r
from app.services import feishu_client as fs, settings_service

NO = "1234567890123456789"
PEER = "a" * 64


def morning():
    return datetime.combine(s.today(), time(10), tzinfo=s.CN)


def add(db, *, correct=True, action="quote", number=None, progress="pending", day=None):
    day = day or s.today() - timedelta(days=1)
    employee = "tb697331180593" if day.weekday() == 5 else "鹭鸶"
    event = None if action == "empty" else s.Event(peer=PEER, alias="甲**aaaa", at="18:00", topic=action, action=action,
                    summary="客服答应补充的具体事项", evidence="promise", progress=progress,
                    order_no=number, due=day)
    packet = s.Packet(schema_version=1, day=day, employee=employee if correct else "other",
                      shop="畔色木作", conversations=1, messages=5, inspected=1, images=0, hidden=0,
                      events=[event] if action != "empty" else [])
    s.ingest(db, packet, "stub")
    db.commit()


@pytest.fixture
def calls(db_session, monkeypatch):
    monkeypatch.delenv("PANSE_DISABLE_NOTIFY", raising=False)
    monkeypatch.setattr(s.customer_deepseek, "configured_key", lambda *_: "")
    settings_service.set_value(db_session, "feishu_push_chat_id", "oc_factory")
    db_session.commit()
    state = dict(post=[], patch=[], gets=[], name="畔色系统群", deleted=False, fail=False)

    def request(db, method, url, **kwargs):
        if method == "POST":
            state["post"].append(kwargs["json"])
            if state["fail"]:
                raise fs.FeishuError("network error")
            return {"message_id": "om_once"} if not state.get("no_id") else {}
        if method == "PATCH":
            assert url.endswith("/om_once")
            state["patch"].append(kwargs["json"])
            return {}
        assert method == "GET"
        state["gets"].append(url)
        if "/chats/" in url:
            assert url.endswith("/oc_factory")
            return {"name": state["name"]}
        assert url.endswith("/messages/om_once")
        return {"items": [{"message_id":"om_once","chat_id": "oc_factory", "msg_type": "interactive",
                           "deleted": state["deleted"]}]}
    monkeypatch.setattr(fs, "_req", request)
    return state


def test_missing_late_report_done_and_dedup(db_session, calls):
    db = db_session
    assert r.remind(db, now=morning()-timedelta(seconds=1))["state"] == "quiet"
    assert not calls["post"]
    result = r.remind(db, now=morning())
    assert not result["report_ready"] and result["state"] == "verified"
    post, = calls["post"]
    assert post["receive_id"] == "oc_factory" and post["uuid"]
    assert "未收到" in post["content"] and "暂无待处理" not in post["content"]
    assert r.remind(db, now=morning())["state"] == "unchanged"
    add(db)
    assert r.remind(db, now=morning())["state"] == "updated"
    assert "补报价" in calls["patch"][0]["content"] and "已逾期" in calls["patch"][0]["content"]
    row = next(s.visible_rows(db))[0]
    s.record(row, "done", "test")
    db.commit()
    assert r.remind(db, now=morning())["open"] == 0
    assert "暂无待处理" in calls["patch"][1]["content"]
    assert r.remind(db, now=morning().replace(hour=12))["state"] == "unchanged"
    assert len(calls["post"]) == 1 and len(calls["patch"]) == 2
    assert r.remind(db, now=morning() + timedelta(days=1))["state"] == "verified"
    assert len(calls["post"]) == 2 and calls["post"][1]["uuid"] != post["uuid"]


@pytest.mark.parametrize("hour", [0, 9, 21, 23])
def test_quiet(db_session, calls, hour):
    assert r.remind(db_session,now=morning().replace(hour=hour))["state"] == "quiet"
    assert not calls["post"] and not calls["gets"]


@pytest.mark.parametrize("case", ["wrong_group","disabled","same_alert","no_chat"])
def test_no_wrong_group(db_session,calls,monkeypatch,case):
    if case == "disabled":
        monkeypatch.setenv("PANSE_DISABLE_NOTIFY","1")
    elif case == "wrong_group":
        calls["name"]="别的群"
    elif case == "same_alert":
        settings_service.set_value(db_session,"feishu_alert_chat_id","oc_factory")
    else:
        settings_service.set_value(db_session,"feishu_push_chat_id","")
    r.remind(db_session, now=morning())
    assert not calls["post"]


@pytest.mark.parametrize("case", ["fail","no_id","deleted"])
def test_unverified_never_resend(db_session,calls,case):
    calls[case] = True
    assert r.remind(db_session, now=morning())["_run_status"] == "fail"
    db_session.close()
    calls[case] = False
    outcome = r.remind(db_session, now=morning())
    if case == "deleted":
        assert outcome["state"] == "verified"
    else:
        assert outcome["_run_status"] == "fail"
    assert len(calls["post"]) == 1
    assert db_session.scalar(select(SystemSetting).where(SystemSetting.key.startswith(r.PREFIX)))


def test_only_expected_shift_and_only_open(db_session,calls):
    add(db_session,correct=False,progress="conditional")
    card,stats = r.digest(db_session,s.today())
    assert not stats["report_ready"] and not stats["open"]
    assert "未收到" in str(card)
    add(db_session,action="empty")
    assert r.digest(db_session,s.today())[1]["report_ready"]


@pytest.mark.parametrize("case", ["valid","remote","refund","partial","void","withdraw","quantity","sku","bad_file","held"])
def test_custom_order_digest(db_session,calls,monkeypatch,case):
    db = db_session
    data = b"\xff\xd8\xffvalid"
    monkeypatch.setattr(s.import_storage,"read",lambda path:data if case!="bad_file" else b"damaged")
    db.add_all([ChatCustomer(peer=PEER,nickname="不发到群里的昵称"),
                ChatOrder(peer=PEER,number=NO,evidence="label")])
    order = Order(order_no=NO,shop="畔色木作",platform="淘宝",paid_amount=500,status="paid",
                  is_remote_ship=case=="remote",production_note="等通知再制单" if case=="held" else "")
    line = OrderDetail(order_no=NO,sub_order_no="123",factory_no=787,qty=1,sku_code="custom99",
                       sku_name="定制柜",factory_delivery_state="sent",factory_delivery_message_id="om_sheet",
                       line_status="paid",amount=500,refund_amount={"partial":30,"refund":500}.get(case,0))
    db.add_all([order,line])
    db.flush()
    snapshot = {"schema":"factory-line-v2","content_sha256":sha256(data).hexdigest(),
                "sku_code":"wrong" if case=="sku" else line.sku_code,"qty":2 if case=="quantity" else 1}
    meta = dict(order_no=NO,sub_order_no="123",line_id=line.id,line_delivery=True,pushed=True,
                factory_no_at_render=787,rendered_line=snapshot,delivery_superseded=case=="withdraw")
    db.add(ImportedFile(kind="order_sheet_sent",stored_path="secret",file_hash=sha256(data).hexdigest(),row_summary=meta))
    db.flush()
    if case=="void":
        db.add(ImportedFile(kind="order_sheet_void",stored_path="void",row_summary=meta))
    add(db, action="spec", number=NO)
    valid = case in ("valid","partial")
    assert r.remind(db,now=morning())["linked"] == int(valid)
    content = calls["post"][0]["content"]
    assert ("畔色787单" in content) == valid
    assert ("未匹配有效制单图" in content) != valid
    assert all(x not in content for x in (NO,PEER,"不发到群里的昵称","具体事项","secret"))
    assert s.board(db,include_sheets=True)["tasks"][0]["sheet_check"] != valid
    assert not s.board(db)["tasks"][0]["sheets"]
    assert line.factory_no==787 and line.factory_delivery_message_id=="om_sheet"


def test_reminder_scheduler_in_shanghai(monkeypatch):
    from apscheduler.triggers.cron import CronTrigger
    from app.services import scheduler
    monkeypatch.setattr(scheduler, '_REGISTRY', {})
    monkeypatch.setattr(scheduler, '_SCHEDULER', None)
    scheduler._register_default_jobs()
    cfg = scheduler._REGISTRY["customer_followup_reminder"]
    assert cfg["fn"] is r.remind and cfg["enabled"]
    trigger = CronTrigger(**cfg["cron"])
    assert trigger.get_next_fire_time(None, morning().replace(hour=1)) == morning()
    assert trigger.get_next_fire_time(None, morning().replace(hour=21)) == morning() + timedelta(days=1)


def test_alert_previous_day_manual_close_and_note(db_session,calls):
    add(db_session,day=s.today()-timedelta(days=2))
    assert r.remind(db_session,now=morning())["open"] == 1
    assert '补报价' in calls['post'][0]['content'] and '未收到' in calls['post'][0]['content']
    row = next(s.visible_rows(db_session))[0]
    s.record(row,'dismissed','operator')
    db_session.commit()
    assert r.remind(db_session,now=morning())['open'] == 0
    assert len(calls['post'])==1
    assert '补报价' not in calls['patch'][0]['content']
