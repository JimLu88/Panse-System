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
                     evidence="promise", summary="明天给客户补发图纸", at="12:20"), **extra)


def packet(*events, days=1):
    return s.Packet(schema_version=1, shop="畔色木作", employee="客服甲",
                    day=s.today()-timedelta(days=days), conversations=1,
                    inspected=1, messages=5, hidden=1, images=1, events=list(events))


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(s.settings_service, "get_ai_config", lambda *_: {})
    monkeypatch.setattr(s.ai_provider, "build_provider", lambda cfg: None)


@pytest.mark.parametrize("fields", [
    dict(evidence="inquiry"), dict(evidence="answered"), dict(evidence="risk"),
    dict(action="spec"), dict(action="reply", summary="这个尺寸可能做错"),
    dict(evidence="resolved"), dict(order_no=NO, evidence="risk"),
])
def test_no_purchase_no_guess(db_session, fields):
    s.ingest(db_session, packet(event(**fields)), "a")
    assert not s.board(db_session)["tasks"]


@pytest.mark.parametrize("reason", ["request", "promise", "unfinished"])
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
    assert s.board(db_session)["tasks"][0]["order_no"] == NO
    assert not db_session.dirty and not db_session.new
    order.status = "cancelled"
    db_session.flush()
    assert s.board(db_session)["tasks"] == []


def test_only_labels_to_provider(db_session, monkeypatch):
    def chat(**kw):
        assert "测试" not in str(kw) and NO not in str(kw) and "明天" not in str(kw)
        assert "图纸" in kw["user"]
        return SimpleNamespace(text='["跟单"]')
    monkeypatch.setattr(s.ai_provider,"build_provider", lambda cfg: SimpleNamespace(chat=chat,model="test"))
    s.ingest(db_session, packet(event(order_no=NO)), "a")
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


def test_incomplete():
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
    quote = dict(row=1,at="14:50",topic="table",action="quote",summary="用户要求补实木桌报价",evidence="request")
    results = dict(reviewed=1,day=day,staff=staff,shop="畔色木作",events=[
        quote,dict(quote,evidence="answered",topic="b"),dict(quote,action="spec",topic="c",evidence="risk")])
    with pytest.raises(ValueError,match="wrong service shift"):
        module["encode"](dict(roster,staff="其他"),dict(results,staff="其他"))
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
