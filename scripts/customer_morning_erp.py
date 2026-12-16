"""Run in the existing ERP environment. Use the stock group checks and daily claim."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import sys

from sqlalchemy import select
from app.models.customer_history import ChatMessage
from app.models.customer_followup import FollowupDay
from app.services import customer_followup as service, customer_followup_reminder as reminder
from app.services import scheduler, settings_service


def dispatch(db, proof, now):
    today = now.astimezone(service.CN).date()
    yesterday = today - timedelta(days=1)
    if proof["day"] != yesterday.isoformat():
        return {"state": "wrong_day"}
    # Only one clock may own the ERP sender. Do not run alongside a re-enabled native timer.
    if scheduler._load_overrides().get("customer_followup_reminder", {}).get("enabled") is not False:
        return {"state": "native_timer"}
    staff = "tb697331180593" if yesterday.weekday() == 5 else "鹭鸶"
    report = db.get(FollowupDay, f"{yesterday}-{staff}")
    if not report:
        return {"state": "waiting_erp"}
    cov = report.coverage
    if not (report.employee == staff and report.day == yesterday and
            report.digest == proof["digest"] and cov["shop"] == "畔色木作" and
            0 < cov["conversations"] == cov["inspected"] == proof["customers"] and
            cov["messages"] == proof["messages"] >= proof["customers"]):
        return {"state": "incomplete"}
    source = f"{yesterday} · {staff}"
    rows = db.execute(select(ChatMessage.peer, ChatMessage.digest).where(
        ChatMessage.source == source, ChatMessage.day == yesterday).order_by(ChatMessage.seq)).all()
    if (len(rows) != proof["messages"] or len({x.peer for x in rows}) != proof["customers"]
            or sha256("".join(x.digest for x in rows).encode()).hexdigest() != proof["archive"]):
        return {"state": "archive_mismatch"}
    if proof["check_only"] is True:
        return {"state": "ready"}
    if proof["check_only"] is not False or not 10 <= now.hour < 21:
        return {"state": "quiet"}
    # A lost HTTP response is not a reason to post again. A known id can be read back.
    key = reminder.PREFIX + today.isoformat()
    old = json.loads(settings_service.get(db, key, env_fallback=False) or "{}")
    if old.get("state") == "verified" and old.get("mid"):
        return {"state": "unchanged"}
    if old and not old.get("mid"):
        return {"state": "uncertain"}
    result = reminder.remind(db, now=now)
    if result.get("_run_status") == "fail":
        db.rollback()
        saved = json.loads(settings_service.get(db, key, env_fallback=False) or "{}")
        return {"state": "uncertain" if saved and not saved.get("mid") else "failed"}
    return {k: result[k] for k in ("state", "report_ready", "open", "linked") if k in result}


if __name__ == "__main__":
    from app.database import SessionLocal
    with SessionLocal() as session:
        print(json.dumps(dispatch(session, json.load(sys.stdin), datetime.now(service.CN))))
