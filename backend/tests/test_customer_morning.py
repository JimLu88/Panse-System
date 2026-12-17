import sys
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import customer_morning as pc
import customer_morning_erp as gate
from app.models.customer_history import ChatMessage
from app.models.customer_followup import FollowupDay
from app.services import feishu_client as fs, settings_service


@pytest.fixture
def case(monkeypatch, db_session):
    db = db_session
    day = gate.service.today() - timedelta(days=1)
    staff = pc.shift(day.isoformat())
    now = datetime.combine(day + timedelta(days=1), datetime.min.time(), pc.SH).replace(hour=10)
    cfg = {"customer_followup_reminder": {"enabled": False}}
    monkeypatch.setattr(gate.scheduler, "_load_overrides", lambda: cfg)
    monkeypatch.delenv("PANSE_DISABLE_NOTIFY", raising=False)
    settings_service.set_value(db, "feishu_push_chat_id", "oc_test_only")
    db.commit()
    calls = []
    def transport(db, method, url, **kwargs):
        calls.append(method)
        if method == "POST":
            assert kwargs["json"]["receive_id"] == "oc_test_only"
            return {"message_id": "om_test"}
        if url.endswith("/chats/oc_test_only"):
            return {"name": gate.reminder.FACTORY_NAME}
        assert url.endswith("/messages/om_test")
        return {"items": [dict(message_id="om_test", chat_id="oc_test_only",
                               msg_type="interactive", deleted=False)]}
    monkeypatch.setattr(fs, "_req", transport)
    msg = ChatMessage(source=f"{day} · {staff}", seq=1, peer="c"*64, day=day, clock="12:00:00",
                      speaker="客户", body="测试", original="测试", label="", digest="a"*64)
    report = FollowupDay(key=f"{day}-{staff}", day=day, employee=staff, digest="d"*64,
                         coverage=dict(conversations=1, inspected=1, messages=1, shop="畔色木作"),
                         model="deepseek-v4-flash")
    proof = dict(day=day.isoformat(), customers=1, messages=1, digest=report.digest,
                 archive=sha256(msg.digest.encode()).hexdigest(), check_only=False)
    return db, proof, msg, report, now, calls, cfg


@pytest.mark.parametrize("minute", [0, 10, 50])
def test_late_report_only_once(case, minute):
    db, proof, msg, report, now, calls, _ = case
    assert gate.dispatch(db, proof, now)["state"] == "waiting_erp"
    db.add_all([msg, report])
    db.commit()
    assert gate.dispatch(db, proof, now - timedelta(seconds=1))["state"] == "quiet"
    assert gate.dispatch(db, dict(proof, check_only=True), now)["state"] == "ready"
    assert not calls
    assert gate.dispatch(db, proof, now.replace(minute=minute))["state"] == "verified"
    assert gate.dispatch(db, proof, now.replace(hour=12))["state"] == "unchanged"
    assert calls == ["GET", "POST", "GET"]


@pytest.mark.parametrize("bad", ["roster", "count", "digest", "review", "missing", "message",
                                 "other_day", "staff", "shop", "clock", "timer"])
def test_hold(case, bad):
    db, proof, msg, report, now, calls, cfg = case
    if bad == "roster": proof["customers"] = 0
    if bad == "count": proof["messages"] = 2
    if bad == "digest": proof["digest"] = "f"*64
    if bad == "review": report.coverage["inspected"] = 0
    if bad == "message": msg.digest = "b"*64
    if bad == "other_day": proof["day"] = now.date().isoformat()
    if bad == "staff": report.employee = "wrong"
    if bad == "shop": report.coverage["shop"] = "wrong"
    if bad == "clock": now = now.replace(hour=21)
    if bad == "timer": cfg.clear()
    db.add(report)
    if bad != "missing": db.add(msg)
    db.commit()
    assert gate.dispatch(db, proof, now)["state"] in (
        "incomplete", "archive_mismatch", "wrong_day", "quiet", "native_timer")
    assert not calls


def test_no_second_post_when_receipt_unknown(case, monkeypatch):
    db, proof, msg, report, now, calls, _ = case
    db.add_all([msg, report])
    db.commit()
    function = fs._req
    def no_mid(*args, **kw):
        answer = function(*args, **kw)
        return {} if args[1] == "POST" else answer
    monkeypatch.setattr(fs, "_req", no_mid)
    assert gate.dispatch(db, proof, now)["state"] == "uncertain"
    db.close()
    assert gate.dispatch(db, proof, now)["state"] == "uncertain"
    assert calls == ["GET", "POST"]


def test_windows_retry_only_until_complete(case, monkeypatch, tmp_path):
    _, proof, _, _, now, _, _ = case
    monkeypatch.setattr(pc, "ROOT", tmp_path)
    attempts = iter([{"state": "waiting_roster"}, {"state": "needs_review"}, proof])
    monkeypatch.setattr(pc, "proof", lambda day: next(attempts))
    sent = []
    def fake(p, *, check_only):
        sent.append(p)
        return {"state": "verified"}
    monkeypatch.setattr(pc, "call_erp", fake)
    for i, expected in enumerate(["waiting_roster", "needs_review", "verified", "verified"]):
        assert pc.tick(now + timedelta(minutes=i*10), check_only=False)["state"] == expected
    assert len(sent) == 1


def test_real_review_file_issues_hold(monkeypatch, tmp_path):
    day = "2026-12-12"
    monkeypatch.setattr(pc.daily, "STATE", tmp_path)
    monkeypatch.setattr(pc.daily.receipt, "root", tmp_path)
    assert pc.proof(day)["state"] == "waiting_roster"
    pc.daily.persist(tmp_path / (day + ".json"), dict(day=day, source_day=day,
                     staff=pc.shift(day), stage="verification_required"))
    assert pc.proof(day)["state"] == "verification_required"
    folder = tmp_path / (day + "-tb697331180593")
    folder.mkdir()
    (folder / "history.json").write_text("{}")
    assert pc.proof(day)["state"] == "waiting_review"
    pc.daily.persist(folder / "deepseek-review.json", {"checks": {"issues": [[1, "unverified"]]}})
    assert pc.proof(day)["state"] == "needs_review"
