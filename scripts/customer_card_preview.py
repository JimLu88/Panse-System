"""Render a private preview from ERP's digest. No messaging client or real database writes."""
from datetime import date, timedelta
from html import escape
import json
import subprocess

from customer_archive import SSH
from customer_followup_packet import require

# Run the same card builder as ERP against a disposable copy of earlier tasks.
# Pass the validated packet as JSON data only. No raw chat, screenshots or secrets.
MODEL = """
import json, sys, hashlib
from datetime import timedelta
from sqlalchemy.orm import Session
from sqlalchemy import create_engine, select, text
from unittest.mock import patch
from app.database import SessionLocal
from app.models.customer_followup import Followup, FollowupDay
from app.services import customer_followup as s, customer_followup_reminder as cards
buf=sys.stdin.buffer.read()
p=s.Packet.model_validate_json(buf)
engine=create_engine("sqlite:///:memory:")
for t in (Followup,FollowupDay): t.__table__.create(engine)
with SessionLocal() as src, Session(engine) as db:
    src.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    assert src.scalar(text("SHOW transaction_read_only"))=="on"
    for row in src.scalars(select(Followup).where(Followup.day < p.day)):
        db.add(Followup(**{k:getattr(row,k) for k in ("key","day","employee","fact","state","revision")},actions=[]))
    db.commit()
    linked, sheets=s.linked_orders,s.sheet_links
    with patch.object(s,"linked_orders",lambda _,ns:linked(src,ns)), \
         patch.object(s,"sheet_links",lambda _,entries:sheets(src,entries)), \
         patch.object(s,"route",lambda _,events:(["客服"]*len(events),"模拟")):
        h=hashlib.sha256(buf).hexdigest()
        assert s.ingest(db,p,h)
        db.flush()
        assert not s.ingest(db,p,h)
        result,meta=cards.digest(db,p.day+timedelta(days=1))
        assert meta["report_ready"]
        print(json.dumps(dict(title=result["header"]["title"]["content"],
            lines=result["elements"][0]["text"]["content"],count=meta["open"])))
"""


def project(envelope):
    import shlex
    cmd = "sudo -n /usr/local/bin/docker exec -i panse-system-api-1 python -B -c "
    proc = subprocess.run(
        SSH + [cmd + shlex.quote(MODEL)],
        input=json.dumps(envelope, ensure_ascii=False).encode(),
        capture_output=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    require(proc.returncode == 0, "preview_failed")
    return json.loads(proc.stdout.splitlines()[-1])


def save(path, day, *, card=None, issues=(), note="", coverage=None):
    day = date.fromisoformat(day)
    slot = day + timedelta(days=1)
    if card is None:
        require(bool(note), "missing_preview_status")
        title, body = "日报尚未生成", note
    else:
        title, body = card["title"], card["lines"]
        require(coverage and coverage[0] > 0 and coverage[1] >= coverage[0], "missing_coverage")
    label = "等待资料" if not card else ("草稿 · 有待核事项" if issues else "模拟预览")
    reasons = {
        "shipping_note_not_verified": "发货前通知需要核对订单和备注",
        "drawing_needs_image_check": "需要确认已发图片是否为客户要求的图纸",
        "different_order": "订单号不一致",
    }
    more = "".join(f"<li>第 {int(i)} 位 · {reasons.get(code,'需核对原会话')}</li>" for i,code in issues)
    if more:
        more = "<h3>待核，不计入上面的数量</h3><ul>" + more + "</ul>"
    checked = f" · {coverage[0]} 位客户 · {coverage[1]} 条消息" if card else ""
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{day} 客服待办</title>
<style>body{{margin:0;background:#f3f5f8;color:#1f3246;font:16px/1.8 'Microsoft YaHei',sans-serif}}
main{{max-width:580px;margin:7vh auto;padding:24px}}article{{border:1px solid #e0e7ee;background:white;border-radius:14px;overflow:hidden}}
h2{{margin:0;background:#e8f1fc;color:#174d86;padding:14px 22px;font-size:21px}}
p{{white-space:pre-line;padding:0 22px}}small{{color:#536576}}h3{{font-size:16px;color:#9a531b}}ul{{padding-left:22px}}</style>
<main><small>{day} 客服记录{checked}</small><h1 style="font-size:19px">{label} · 未发群</h1>
<article><h2>{escape(title)}</h2><p>{escape(body)}</p></article>{more}
<small>对应提醒时间为 {slot} 10:00。预览不会发送消息。</small></main></html>"""
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(page, encoding="utf8")
    pending.replace(path)
