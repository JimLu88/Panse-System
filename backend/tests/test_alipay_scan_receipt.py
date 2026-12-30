import json
import os
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.finance import AlipayFlow
from app.models.import_file import ImportedFile
from app.services import (
    alipay_collection_audit as audit, alipay_import, alipay_scan_receipt as receipt,
    agent_ingest_service as ingest, feishu_bot_service as bot, import_storage,
    platform_scan_service as scan, realtime_sync_service, web_agent_service as agent,
)


@pytest.fixture
def sample(tmp_path, monkeypatch, db_session):
    now = datetime.now(receipt.ZONE).replace(microsecond=0)
    first = (now - timedelta(days=30)).date()
    stamp = datetime.combine(first, datetime.min.time()) + timedelta(hours=10)
    folder = tmp_path / str(now.date()) / "alipay" / "主力"
    folder.mkdir(parents=True)
    path = folder / f"alipay_main_{first}_{now.date()}.csv"
    body = (f"支付宝交易记录明细查询\n账号:[10000008812]\n起始日期:[{first} 00:00:00] "
            f"终止日期:[{now.replace(tzinfo=None)}]\n交易号,交易创建时间,类型,金额,收/支,商品名称\n"
            f'123,{stamp},即时到账交易,25.00,支出,"桌,柜"\n'
            f"456,{stamp},即时到账交易,99.00,收入,样品\n")
    path.write_bytes(body.encode("gb18030"))
    meta = dict(ok=True, tier="personal-alipay", date_from=str(first), date_to=str(now.date()),
                downloads=[r"\\nas\agent_output" + "\\" + str(path.relative_to(tmp_path)).replace("/", "\\")])
    monkeypatch.setattr(ingest, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(import_storage, "get_root", lambda: tmp_path)
    monkeypatch.setattr(scan, "time", SimpleNamespace(time=lambda: now.timestamp()-2))
    ingest._save_json(db_session, ingest.KEY_PENDING_SCAN, ["alipay_main", "bal_alipay_main", "wanshifu"])
    ingest._save_json(db_session, ingest.KEY_STATE, {"taobao_report": "old"})
    db_session.commit()
    return SimpleNamespace(path=path, meta=meta, start=now.timestamp()-2, stamp=stamp, body=body)


def mobile(db, stamp, amount=-25, kind="手机账单支出"):
    db.add(AlipayFlow(account="主力号", transaction_no="123", transaction_type=kind,
                      amount=Decimal(amount), transaction_time=stamp))
    db.commit()


def run(db, monkeypatch, sample, *, wrong_job=False):
    calls, cards, workers = [], [], []
    final = dict(id="another" if wrong_job else "J", target="alipay_main", kind="run",
                 status="done", result=sample.meta)
    reads = iter([{"status": "awaiting_scan"}, {"status": "running"},
                  {"ok": False, "error": "504 Gateway Timeout"},
                  {"status": "awaiting_scan"}, final])
    monkeypatch.setattr("app.database.SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setattr(scan, "threading", SimpleNamespace(Thread=lambda target, **kw:
                        SimpleNamespace(start=lambda: workers.append(target))))
    monkeypatch.setattr(agent, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(agent, "ensure_online", lambda *a, **kw: {"online": True})
    monkeypatch.setattr(agent, "request_stop", lambda *a, **kw: calls.append("stop"))
    monkeypatch.setattr(agent, "_post", lambda db, path, *a, **kw: calls.append(path) or {"job": "J"})
    monkeypatch.setattr(agent, "get_job", lambda db, j: calls.append(j) or next(reads))
    monkeypatch.setattr(ingest, "run_ingest", lambda *a, **kw: pytest.fail("no broad ingest"))
    monkeypatch.setattr(agent, "run_task", lambda *a, **kw: pytest.fail("no second export"))
    monkeypatch.setattr(bot, "_safe_reply", lambda db, mid, card: cards.append((mid, str(card))))
    monkeypatch.setattr(realtime_sync_service, "trigger", lambda reason: calls.append(reason))
    event = {"message": {"message_id":"M", "message_type":"text", "content":json.dumps({"text":"支付宝扫码"})}}
    assert bot.on_message_event(db, event)["started"]
    assert "下载授权" in cards[0][1] and "更新订单" not in cards[0][1]
    workers.pop()()
    assert calls[:6] == ["/api/login/alipay_main"] + ["J"]*5
    assert not scan.start_login(db, "alipay", request_id="M")["started"]
    return calls, cards


def test_two_approvals_phone_overlap_and_duplicate(db_session, monkeypatch, sample):
    db = db_session
    mobile(db, sample.stamp)
    calls, cards = run(db, monkeypatch, sample)
    assert calls[6:] == ["import:alipay:主力号", "stop"]
    assert len(cards) == 2 and cards[-1][0] == "M" and "新增 1 笔" in cards[-1][1]
    assert "订单" not in scan.status_text(db) and "已有 1 笔" in scan.status_text(db)
    assert ingest.get_pending_scans(db) == ["bal_alipay_main", "wanshifu"]
    assert ingest._load_json(db, ingest.KEY_STATE)["taobao_report"] == "old"
    assert db.query(AlipayFlow).count() == 2
    assert db.query(AlipayFlow).filter_by(transaction_no="123").one().transaction_type == "手机账单支出"
    assert db.query(ImportedFile).one().row_summary["reconciliation_ok"]
    again = receipt.prepare(db, meta=sample.meta, started=sample.start, job="J")
    assert again["inserted"] == 0 and again["skipped_duplicate"] == 2
    assert db.query(ImportedFile).count() == 1
    sample.path.write_bytes(sample.body.replace("10000008812", "20000008812").encode("gb18030"))
    with pytest.raises(ValueError, match="上次已验"):
        receipt.prepare(db, meta=sample.meta, started=sample.start, job="K")
    r = audit.reconcile([("1", sample.body)], [
        ("123", "手机账单支出", -25, sample.stamp.date()),
        ("456", "即时到账交易", 99, sample.stamp.date()),
    ], start=sample.stamp.date(), end=sample.stamp.date())
    assert r["ok"]


@pytest.mark.parametrize("bad", ["old", "account", "path", "missing", "job", "amount", "time", "tier", "duplicate", "archive"])
def test_no_bad_receipt_commits(db_session, monkeypatch, sample, bad):
    if bad == "old":
        os.utime(sample.path, (1,1))
    elif bad == "account":
        sample.path.write_bytes(sample.body.replace("8812", "9999").encode("gb18030"))
    elif bad == "path":
        sample.meta["downloads"][0] = sample.meta["downloads"][0].replace("主力", "企业")
    elif bad == "missing":
        sample.meta["downloads"] = []
    elif bad == "duplicate":
        sample.meta["downloads"] *= 2
    elif bad == "tier":
        sample.meta["tier"] = "other"
    elif bad == "amount":
        mobile(db_session, sample.stamp, -29)
    elif bad == "time":
        mobile(db_session, sample.stamp+timedelta(seconds=1))
    elif bad == "archive":
        monkeypatch.setattr(import_storage, "read", lambda _: b"different")
    before = db_session.query(AlipayFlow).count()
    calls, cards = run(db_session, monkeypatch, sample, wrong_job=bad=="job")
    assert ("待核对" if bad == "job" else "核对未通过") in cards[-1][1]
    assert "已入库" not in cards[-1][1]
    assert "alipay_main" in ingest.get_pending_scans(db_session)
    assert calls[6:] == ([] if bad == "job" else ["stop"])
    assert db_session.query(AlipayFlow).count() == before
    assert db_session.query(ImportedFile).count() == 0


def test_other_types_and_accounts_do_not_collapse(db_session, sample):
    mobile(db_session, sample.stamp, kind="分账")
    row = dict(transaction_no="123", transaction_type="即时到账交易",
               transaction_time=sample.stamp, amount=-25)
    for account in ("主力号", "企业号"):
        assert alipay_import.import_alipay_rows(db_session,[row],account=account).inserted == 1
    assert db_session.query(AlipayFlow).count() == 3
