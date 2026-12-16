from datetime import timedelta
from types import SimpleNamespace
import json

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app import page_permissions
from app.api.customer_followup import Decision, decide
from app.models.order import Order
from app.services import customer_followup as s

NO = "1234567890123456789"


def event(**extra):
    return dict(dict(peer="c"*64, alias="测试**cccc", topic="case1", action="drawing",
                     progress="completed" if extra.get("evidence") in ("answered","resolved") else "pending", evidence="promise", summary="明天给客户补发图纸", at="12:20"), **extra)


def packet(*events, days=1):
    return s.Packet(schema_version=1, shop="畔色木作", employee="客服甲",
                    day=s.today()-timedelta(days=days), conversations=1,
                    inspected=1, messages=5, hidden=1, images=1, events=list(events))


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(s.customer_deepseek, "configured_key", lambda *_: "")

@pytest.mark.parametrize("fields", [
    dict(evidence="unfinished"), dict(evidence="inquiry"), dict(evidence="answered"), dict(evidence="risk"),
    dict(action="spec"), dict(action="reply", summary="这个尺寸可能做错"),
    dict(evidence="resolved"), dict(order_no=NO, evidence="risk"),
])
def test_no_purchase_no_guess(db_session, fields):
    s.ingest(db_session, packet(event(**fields)), "a")
    assert not s.board(db_session)["tasks"]


@pytest.mark.parametrize("reason", ["request", "promise"])
def test_explicit_without_order(db_session, reason):
    s.ingest(db_session, packet(event(evidence=reason)), "a")
    item, = s.board(db_session)["tasks"]
    assert item["order_no"] is None and item["group"] == "设计"


@pytest.mark.parametrize("kwargs", [
    {"shop":"其他"}, {"status":"pending_payment"}, {"status":"cancelled"}, {"is_refill":True},
    {"paid_amount":0}, {"platform":"小红书"}, {"platform_field_state":{"shipping_only":True}},
    {"status":"shipped"}, {"status":"signed"},
])
def test_invalid_purchase(db_session, kwargs):
    db_session.add(Order(**dict(dict(platform="淘宝", shop="畔色木作", order_no=NO, status="paid", paid_amount=80), **kwargs)))
    db_session.flush()
    s.ingest(db_session, packet(event(order_no=NO, evidence="risk", action="spec")), "a")
    assert s.board(db_session)["tasks"] == []


def test_dynamic_match_and_no_writes(db_session):
    s.ingest(db_session, packet(event(order_no=NO, action="spec", evidence="risk")), "a")
    assert s.board(db_session)["tasks"] == []
    order = Order(platform="淘宝", shop="畔色木作", order_no=NO, status="paid", paid_amount=100)
    db_session.add(order)
    db_session.flush()
    assert s.board(db_session)["tasks"] == []  # No task without an explicit request, even after linking.
    assert not db_session.dirty and not db_session.new
    order.status = "cancelled"
    db_session.flush()
    assert s.board(db_session)["tasks"] == []


def test_only_labels_to_provider(db_session, monkeypatch):
    calls = []
    def chat(key, system, entries, **kw):
        calls.append(entries)
        assert "测试" not in str(entries) and NO not in str(entries) and "明天" not in str(entries)
        assert "图纸" in str(entries)
        return {"groups":["跟单"]}
    monkeypatch.setattr(s.customer_deepseek, "complete", chat)
    s.ingest(db_session, packet(event(order_no=NO)), "a")
    assert len(calls) == 1 and "图纸" in str(calls[0]) and NO not in str(calls)
    assert s.board(db_session)["tasks"][0]["group"] == "跟单"


def test_resolution_and_replay(db_session):
    p = packet(event(), days=3)
    assert s.ingest(db_session,p,"a")
    assert not s.ingest(db_session,p,"a")
    with pytest.raises(ValueError):
        s.ingest(db_session,p,"other")
    s.ingest(db_session,packet(event(evidence="resolved",summary="客户已确认收到图纸"),days=2),"b")
    item, = s.board(db_session)["tasks"]
    assert item["state"] == "done"
    s.ingest(db_session,packet(event()),"c")
    assert s.board(db_session)["tasks"][0]["state"] == "done"


def test_manual_and_stale(db_session):
    s.ingest(db_session,packet(event(),days=2),"a")
    item, = s.board(db_session)["tasks"]
    user=SimpleNamespace(username="operator")
    decide(item["key"],Decision(revision=1,state="dismissed"),db_session,user)
    with pytest.raises(HTTPException) as err:
        decide(item["key"],Decision(revision=1,state="open"),db_session,user)
    assert err.value.status_code == 409
    s.ingest(db_session,packet(event()),"b")
    assert s.board(db_session)["tasks"][0]["state"] == "dismissed"
    decide(item["key"],Decision(revision=2,state="open"),db_session,user)
    assert s.board(db_session)["tasks"][0]["state"] == "open"


def test_scan(tmp_path, monkeypatch, db_session):
    monkeypatch.setenv("AGENT_OUTPUT_DIR",str(tmp_path))
    folder=tmp_path/"customer-followup"
    folder.mkdir()
    p=packet(event(),event(topic="case2",action="quote"),days=2)
    file=folder/f"{p.day}-{p.employee}.json"
    file.write_text(p.model_dump_json(),encoding="utf8")
    assert s.scan_inbox(db_session)["imported"] == 1
    assert s.scan_inbox(db_session)["imported"] == 0
    assert len(s.board(db_session)["tasks"]) == 2
    file.write_text("{}",encoding="utf8")
    assert s.scan_inbox(db_session)["invalid_days"] == [str(p.day)]
    assert len(s.board(db_session)["tasks"]) == 2


@pytest.mark.parametrize("field", [dict(raw="private"),dict(summary="联系 13812345678"),
                                   dict(summary="https://example.com"),dict(alias="完整昵称")])
def test_exclude_private(field):
    with pytest.raises(ValidationError):
        packet(event(**field))


def test_incomplete(monkeypatch):
    monkeypatch.setattr(s, "last_shift_day", lambda now=None: s.today()-timedelta(days=1))
    with pytest.raises(ValidationError):
        s.Packet.model_validate(dict(packet(event()).model_dump(),inspected=0))
    with pytest.raises(ValidationError):
        packet(event(),days=0)


def test_permissions():
    assert not page_permissions.is_user_allowed("operator",["orders"],"/api/customer-followup")
    assert page_permissions.is_user_allowed("operator",["customer-followup"],"/api/customer-followup/test/state")



@pytest.mark.parametrize("words", ["宽度可能会做错", "颜色存在风险", "疑似尺寸不对", "规格不一致"])
def test_no_speculation_even_after_mislabel(db_session,words):
    s.ingest(db_session,packet(event(action="reply", summary=words)), "abc")
    assert not s.board(db_session)["tasks"]


def test_concrete_sizing_request_survives_guess(db_session):
    from app.api.customer_followup import pending_count
    s.ingest(db_session,packet(event(evidence="request", action="change", summary="客户要求改成宽680毫米并重画图"),
                               event(evidence="risk", action="spec", summary="尺寸可能做错", at="12:28")), "abc")
    item, = s.board(db_session)["tasks"]
    assert "680" in item["summary"] and pending_count(db_session)["count"] == 1
    decide(item["key"],Decision(revision=1, state="done"),db_session,SimpleNamespace(username="operator"))
    assert pending_count(db_session)["count"] == 0


def test_private_packet_to_board(db_session, tmp_path, monkeypatch):
    import runpy
    from pathlib import Path
    module = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/customer_followup_packet.py"))
    day = str(s.today() - timedelta(days=1))
    person = dict(name="测试用户乙",total=3,image=1,unknown=0,end=True)
    staff = "tb697331180593" if (s.today()-timedelta(days=1)).weekday()==5 else "鹭鸶"
    roster = dict(rows=[person],staff=staff,day=day)
    msg = dict(author=person["name"],date=day,at="14:50:02",text="请给实木桌报个价")
    history = dict(roster, archive=[[msg,msg,msg]])
    original=module["encode"]
    module["encode"]=lambda roster, results:original(roster,results,history)
    quote = dict(row=1,progress="pending",source_line=1,reviewed_through=3,at="14:50",topic="table",action="quote",summary="用户要求补实木桌报价",evidence="request")
    results = dict(reviewed=1,day=day,staff=staff,shop="畔色木作",events=[
        quote,dict(quote,evidence="inquiry",topic="b"),dict(quote,action="spec",topic="c",evidence="risk")])
    with pytest.raises(ValueError,match="wrong service shift"):
        module["encode"](dict(roster,staff="其他"),dict(results,staff="其他"))
    for fields in [dict(reviewed_through=2),dict(source_line=0),dict(evidence="promise"),dict(at="15:30")]:
        with pytest.raises(ValueError):
            original(roster, dict(results,events=[dict(quote,**fields)]), history)
    data = module["encode"](roster,results)
    assert len(data["events"]) == 1 and person["name"] not in json.dumps(data,ensure_ascii=False)
    target = tmp_path / "customer-followup"
    assert module["publish"](data,target) == "saved"
    assert module["publish"](data,target) == "unchanged"
    with pytest.raises(ValueError):
        module["publish"](dict(data,events=[]),target)
    with pytest.raises(ValueError):
        module["encode"](dict(roster,rows=[dict(person,end=False)]),results)
    with pytest.raises(ValueError):
        module["encode"](roster,dict(results,events=[dict(quote,summary="客户测试用户乙要求报价")]))
    monkeypatch.setenv("AGENT_OUTPUT_DIR",str(tmp_path))
    assert s.scan_inbox(db_session)["imported"] == 1
    assert s.board(db_session)["tasks"][0]["summary"] == quote["summary"]
    assert s.scan_inbox(db_session)["imported"] == 0


def test_rollover_and_conditional(db_session):
    from app.api.customer_followup import pending_count
    s.ingest(db_session, packet(event(progress="conditional"), days=3), "p")
    assert pending_count(db_session)["count"] == 0
    assert s.board(db_session)["tasks"][0]["state"] == "waiting"
    s.ingest(db_session, packet(event(), days=2), "q")
    assert pending_count(db_session)["count"] == 1
    s.ingest(db_session, packet(event(progress="waiting_customer"), days=1), "r")
    assert pending_count(db_session)["count"] == 0
    assert s.board(db_session)["tasks"][0]["state"] == "dismissed"


def test_last_answer_excludes_request(db_session):
    s.ingest(db_session,packet(event(),event(at="12:21",evidence="answered")),"s")
    assert not s.board(db_session)["tasks"]


def test_verified_image_and_name(db_session,monkeypatch):
    from hashlib import sha256
    from app.api.customer_followup import sheet, import_storage
    from app.models.customer_history import ChatCustomer, ChatOrder
    from app.models.order import OrderDetail
    from app.models.import_file import ImportedFile
    db=db_session
    user=SimpleNamespace(role="operator",page_perms=["orders","customer-followup"])
    data=b"\xff\xd8\xffimage"
    monkeypatch.setattr(import_storage,"read",lambda _:data)
    db.add_all([ChatCustomer(peer="c"*64,nickname="完整用户昵称"),
                ChatOrder(peer="c"*64,number=NO,evidence="label"),
                Order(platform="淘宝",shop="畔色木作",order_no=NO,status="paid",paid_amount=100)])
    line=OrderDetail(order_no=NO,sub_order_no="333",factory_no=77,factory_delivery_state="sent",
                     factory_delivery_message_id="test",amount=100)
    db.add(line)
    db.flush()
    meta=dict(order_no=NO,sub_order_no="333",line_id=line.id,pushed=True,line_delivery=True,factory_no_at_render=77)
    f=ImportedFile(kind="order_sheet_sent",stored_path="a",file_hash=sha256(data).hexdigest(),row_summary=meta)
    db.add(f)
    s.ingest(db,packet(event(order_no=NO)),"d")
    task=s.board(db,include_sheets=True)["tasks"][0]
    assert task["nickname"]=="完整用户昵称" and "alias" not in task
    assert task["sheets"]==[dict(number=77,id=f.id)]
    assert sheet(task["key"],f.id,db,user).body==data
    assert s.board(db)["tasks"][0]["sheets"]==[]
    for perm in ["orders","customer-followup"]:
        with pytest.raises(HTTPException) as e:
            sheet(task["key"],f.id,db,SimpleNamespace(role="operator",page_perms=[perm]))
        assert e.value.status_code==403
    with pytest.raises(HTTPException):
        sheet(task["key"],f.id+1,db,user)
    for fields in [dict(pushed=False),dict(factory_no_at_render=78),dict(line_id=0),dict(delivery_superseded=True),
                   dict(order_no="wrong"),dict(sub_order_no="000"),dict(recall_verified=True)]:
        f.row_summary=dict(meta,**fields)
        db.flush()
        with pytest.raises(HTTPException):
            sheet(task["key"],f.id,db,user)
    f.row_summary=meta
    db.add(ChatOrder(peer="a"*64,number=NO,evidence="mention"))
    db.flush()
    assert not s.board(db,include_sheets=True)["tasks"][0]["sheets"]


def test_closed_chat_days_range_and_missing_report(db_session, monkeypatch):
    monkeypatch.setattr(s, "last_shift_day", lambda now=None: s.today()-timedelta(days=1))
    from app.api.customer_followup import dashboard
    actor = SimpleNamespace(role="admin", page_perms=[])
    old = s.today()-timedelta(days=60)
    recent = s.today()-timedelta(days=1)
    s.ingest(db_session,packet(event(topic="old"),days=60),"1")
    s.ingest(db_session,packet(days=5),"2")
    s.ingest(db_session,packet(event(topic="new")),"3")
    def view(**kwargs):
        return dashboard(db_session,actor,**kwargs)
    assert len(view(start=old,end=recent)["tasks"]) == 2
    assert len(view(start=old)["tasks"]) == 1
    assert len(view(end=recent)["tasks"]) == 1
    assert not view(start=old+timedelta(days=1))["reports"]
    empty=view(start=s.today()-timedelta(days=5))
    assert empty["reports"] and not empty["tasks"]
    for span in [dict(start=recent,end=old),dict(end=s.today())]:
        with pytest.raises(HTTPException):
            view(**span)


@pytest.mark.parametrize("memo,has", [
    ("通知延迟发货",True),("延迟等通知",True),("发货前请先联系客户",True),("客户要求先通知再发货",True),
    ("无需通知延迟发货",False),("不必发货前通知",False),("取消延迟等通知",False),("发货前通知？",False),
    ("延迟制作",False),("已报价",False),("",False)])
def test_check_shipping_note(db_session,memo,has):
    db_session.add(Order(order_no=NO,platform="淘宝",shop="畔色木作",status="paid",paid_amount=80,seller_memo=memo))
    db_session.flush()
    s.ingest(db_session,packet(event(action="notify",scenario="notice_missing",order_no=NO,
                                     summary="补写发货前先通知客户的备注")),"1")
    assert len(s.board(db_session)["tasks"]) == int(not has)


@pytest.mark.parametrize("action,scenario,wanted", [
    ("install","standard_install",False),("install","return_visit",True),
    ("notify","notice_present",False),("notify","notice_missing",True)])
def test_reviewed_scenario(db_session,action,scenario,wanted):
    s.ingest(db_session,packet(event(action=action,scenario=scenario,
        progress="conditional" if action=="install" else "pending")),"1")
    rows=s.board(db_session)["tasks"]
    assert len(rows)==int(wanted)
    if wanted:
        assert rows[0]["state"]=="open"


def test_full_day_required_even_for_unselected_chat():
    import runpy
    from pathlib import Path
    encode=runpy.run_path(str(Path(__file__).resolve().parents[2]/"scripts/customer_followup_packet.py"))["encode"]
    day=s.today()-timedelta(days=1)
    staff="tb697331180593" if day.weekday()==5 else "鹭鸶"
    people=[dict(name=name,total=1,image=0,unknown=0,end=True) for name in ("甲","乙")]
    roster=dict(staff=staff,day=str(day),rows=people)
    m=dict(author="甲",date=str(day),at="16:00:01",text="请再安排师傅上门")
    history=dict(roster,archive=[[m],[dict(m,author="乙",date=str(s.today()))]])
    ev=dict(action="install",topic="visit",evidence="request",summary="联系安装师傅二次上门",
            progress="conditional",row=1,source_line=1,reviewed_through=1,at="16:00",scenario="return_visit")
    outcomes=dict(staff=staff,day=str(day),shop="畔色木作",reviewed=2,events=[ev])
    with pytest.raises(ValueError,match="mixed days"):
        encode(roster,outcomes,history)
    history["archive"][1][0]["date"]=str(day)
    assert encode(roster,outcomes,history)["events"][0]["progress"]=="pending"
    ev["scenario"]="standard_install"
    assert not encode(roster,outcomes,history)["events"]
    ev.update(action="notify",scenario="notice_present",summary="补充发货前通知客户备注")
    assert not encode(roster,outcomes,history)["events"]
    ev.pop("scenario")
    with pytest.raises(ValueError,match="shipping note"):
        encode(roster,outcomes,history)
    ev.update(scenario="notice_missing")
    assert encode(roster,outcomes,history)["events"][0]["progress"]=="pending"


def test_evening_inbox_and_midnight_retry(tmp_path, monkeypatch, db_session):
    from datetime import datetime
    from app.api.customer_followup import dashboard

    now = datetime(2026, 12, 19, 23, 29, 59, tzinfo=s.CN)

    class Clock:
        @staticmethod
        def now(zone):
            return now.astimezone(zone)

    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setenv("AGENT_OUTPUT_DIR", str(tmp_path))
    day = now.date()
    folder = tmp_path/"customer-followup"
    folder.mkdir()
    p = packet(event()).model_copy(update={"day": day, "employee": "tb697331180593"})
    (folder/f"{day}-{p.employee}.json").write_text(p.model_dump_json(), encoding="utf8")
    actor = SimpleNamespace(role="admin", page_perms=[])
    assert s.scan_inbox(db_session)["imported"] == 0
    with pytest.raises(HTTPException):
        dashboard(db_session, actor, start=day)
    with pytest.raises(ValidationError):
        packet(event(), days=0)
    now += timedelta(seconds=1)
    with pytest.raises(ValidationError):
        packet(event(), days=-1)
    assert s.scan_inbox(db_session) == {"imported": 1, "invalid_days": []}
    view = dashboard(db_session, actor, start=day)
    assert view["through"] == day and view["tasks"][0]["employee"] == p.employee
    assert len(view["reports"]) == 1
    now += timedelta(minutes=30)
    assert s.today() != day and s.last_shift_day() == day
    assert s.scan_inbox(db_session)["imported"] == 0
    assert len(s.board(db_session)["tasks"]) == 1
