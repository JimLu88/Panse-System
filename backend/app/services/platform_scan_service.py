"""Feishu platform selection: isolated login, existing-order resume or main Alipay bill."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time

from sqlalchemy import text

from app.services import settings_service, web_agent_service

_log = logging.getLogger(__name__)

SCAN_WORDS = frozenset(("扫码", "扫码登录", "开始扫码", "/扫码", "二维码", "发二维码", "发送二维码", "我要扫码"))
CHOICES = {"店铺后台扫码": "shop", "支付宝扫码": "alipay", "评价登录扫码": "review"}
# Checked against task login_url/login_key, NOT the task's broad platform label.
# bal_wanshifu is labelled taobao but logs in at wanshifu.com: excluded.
LOGIN_TASKS = {"shop": "taobao_orders", "alipay": "alipay_main", "review": "qianniu_reviews"}
LOGIN_KEYS = {"shop": "taobao", "alipay": "alipay_main", "review": "taobao"}
ACTIVE_KEY = "feishu_platform_login_active"
MENU = "请选择扫码平台：\n1. 店铺后台扫码\n2. 支付宝扫码\n3. 评价登录扫码\n\n请回复对应的完整文字。支付宝扫码将自动下载主力号账单并导入 ERP。\n评价登录扫码用于恢复千牛评价抓取会话，扫码后由原评价定时任务继续核对。若本次已有订单因登录失效暂停，选择店铺后台扫码成功后续跑原订单流程。"


def selection(value: str) -> str | None:
    return CHOICES.get(value.strip())


def status_text(db) -> str:
    value = _load(db, ACTIVE_KEY)
    if value.get("platform") == "alipay":
        return _bill_status(value.get("state"), value.get("bill"))
    names = {"shop": "店铺后台", "alipay": "支付宝", "review": "评价登录"}
    states = {"claimed": "已受理", "running": "等待登录完成",
              "success": "会话已保存，是否有效须由原业务流程核验",
              "failed": "登录流程未完成", "unknown": "结果待核对，请勿重复启动"}
    if not value:
        return "尚无本入口的扫码记录。回复「扫码」选择平台。"
    suffix = ("由原评价定时任务核验并继续处理。" if value.get("platform") == "review"
              else "仅本次已有的待登录订单可续跑。")
    return names.get(value.get("platform"), "平台") + "：" + states.get(value.get("state"), "结果待核对") + "。" + suffix


def _bill_status(state, bill):
    if state == "success" and bill:
        return (f"支付宝主力号账单已入库。新增 {bill['inserted']} 笔，"
                f"已有 {bill['skipped_duplicate']} 笔未重复导入，逐日核对通过。")
    if state in ("claimed", "running"):
        return "支付宝主力号正在登录、下载或核对。若出现下载授权，请再确认一次。"
    if state == "unverified_bill":
        return "支付宝已结束下载，账单核对未通过，本次导入已取消。请核查原文件。"
    if state == "failed":
        return "支付宝登录或下载未完成，尚未确认入库。"
    if state == "success":
        return "支付宝仅确认了登录，未收到可核验的主力号账单。"
    return "支付宝主力号账单入库结果待核对，请勿重复扫码。"


def _load(db, key):
    try:
        return json.loads(settings_service.get(db, key, env_fallback=False) or "{}")
    except (ValueError, TypeError):
        return {"state": "unknown"}


def _claim(db, request_id, platform):
    # Serialize claims across processes; SQLite tests use the process locks.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(20261021, 41)"))
    key = "feishu_login_msg_" + hashlib.sha256(request_id.encode()).hexdigest()
    if _load(db, key):
        db.rollback()
        return None, "这条扫码选择已受理，不重复启动。"
    active = _load(db, ACTIVE_KEY)
    if active.get("state") in {"claimed", "running", "unknown"}:
        db.rollback()
        return None, "已有登录流程进行中或结果待核对，请先完成原流程。"
    value = {"state": "claimed", "platform": platform, "request_key": key}
    settings_service.set_value(db, key, json.dumps(value))
    settings_service.set_value(db, ACTIVE_KEY, json.dumps(value))
    db.commit()  # durable intent before any network action
    return key, None


def _record(db, key, platform, state, job=None, *, bill=None):
    value = {"state": state, "platform": platform, "request_key": key, "job": job}
    if bill:
        value["bill"] = bill
    settings_service.set_value(db, key, json.dumps(value))
    if _load(db, ACTIVE_KEY).get("request_key") == key:
        settings_service.set_value(db, ACTIVE_KEY, json.dumps(value))
    db.commit()


def start_login(db, platform: str, *, request_id: str) -> dict:
    if platform not in LOGIN_TASKS or not request_id:
        return {"started": False, "reason": "请先选择店铺后台扫码、支付宝扫码或评价登录扫码。"}
    from app.services import agent_ingest_service as ingest
    if not ingest._scan_lock.acquire(blocking=False):
        return {"started": False, "reason": "已有扫码流程进行中，请先完成。"}
    if not ingest._orch_lock.acquire(blocking=False):
        ingest._scan_lock.release()
        return {"started": False, "reason": "已有取数任务进行中，请结束后再扫码。"}
    try:
        from app.services.platform_order_resume_service import pending_order
        expected_order = pending_order(db, platform) if platform == "shop" else None
        key, reason = _claim(db, request_id, platform)
        if not key:
            ingest._orch_lock.release()
            ingest._scan_lock.release()
            return {"started": False, "reason": reason}
    except Exception:
        ingest._orch_lock.release()
        ingest._scan_lock.release()
        raise

    def run():
        from app.database import SessionLocal
        d = SessionLocal()
        job = None
        state = "unknown"
        bill = None
        try:
            online = web_agent_service.ensure_online(d, reason="selected_platform_login")
            if not online.get("online"):
                state = "failed"  # no login submission was attempted
                return
            # No transport retry after an ambiguous submission; never call run_task.
            started = time.time()
            result = web_agent_service._post(
                d, "/api/login/" + LOGIN_TASKS[platform], {}, auto_wake=False,
            )
            job = result.get("job")
            if not job:
                return  # unknown intent is retained rather than replayed
            _record(d, key, platform, "running", job)
            if platform == "alipay":
                # Login and download authorization are independent 10-minute gates.
                final = web_agent_service.wait_job(d, job, timeout_s=1560, poll_s=8,
                                                   scan_read_only=True)
                if (final.get("error_code") == "job_status_unavailable"
                        or final.get("id", job) != job
                        or final.get("target", "alipay_main") != "alipay_main"):
                    return
            else:
                final = web_agent_service.wait_job(d, job, timeout_s=720, poll_s=8)
            status = str(final.get("status") or "").lower()
            if status in {"done", "ok", "success"}:
                meta = final.get("result") or {}
                if platform == "alipay" and meta.get("ok") is True:
                    from app.services import alipay_scan_receipt
                    if (final.get("id") != job or final.get("target") != "alipay_main"
                            or final.get("kind") != "run"):
                        return
                    # A finished download with a rejected statement is different
                    # from an unknown POST. Roll it back without blocking other platforms.
                    try:
                        bill = alipay_scan_receipt.prepare(d, meta=meta, started=started, job=job)
                    except (ValueError, OSError, KeyError, TypeError) as exc:
                        d.rollback()
                        _log.warning("Rejected main bill (%s)", type(exc).__name__)
                        state = "unverified_bill"
                        return
                    state = "success"
                elif meta.get("platform") == LOGIN_KEYS[platform] and meta.get("saved_at") and meta.get("cookie_count", 0) > 0:
                    state = "success"  # saved session, not proof of business readiness
                elif meta.get("ok") is False:
                    state = "failed"
            elif status in {"error", "failed", "cancelled", "canceled"}:
                state = "failed"
        except Exception as exc:
            _log.warning("Platform scan not confirmed (%s): %s", platform, type(exc).__name__)
            d.rollback()
            # Keep unknown: a timeout or process failure is not permission to retry.
        finally:
            try:
                # Bill rows, file receipt, pending list and login completion commit together.
                _record(d, key, platform, state, job, bill=bill)
                if platform == "alipay" and (bill or state != "success"):
                    if bill and bill["inserted"]:
                        from app.services import realtime_sync_service
                        try:
                            realtime_sync_service.trigger("import:alipay:主力号")
                        except Exception as exc:
                            _log.warning("Realtime sync unavailable (%s)", type(exc).__name__)
                    from app.services import feishu_bot_service as bot
                    card = bot._result_card("支付宝主力号", _bill_status(state, bill),
                                            "green" if bill else "orange")
                    bot._safe_reply(d, request_id, card)
            finally:
                ingest._orch_lock.release()
                ingest._scan_lock.release()
                try:
                    queued = False
                    if state == "success" and platform == "shop":
                        from app.services.platform_order_resume_service import queue_existing_order
                        queued = queue_existing_order(d, platform=platform, key=key,
                                                      job=job, expected=expected_order)
                    if state in {"success", "failed", "unverified_bill"} and not queued:
                        web_agent_service.request_stop(d, reason="selected_platform_login_finished")
                finally:
                    d.close()
    try:
        threading.Thread(target=run, name="feishu-platform-login", daemon=True).start()
    except Exception:
        ingest._orch_lock.release()
        ingest._scan_lock.release()
        raise
    return {"started": True, "platform": platform, "login_only": platform != "alipay" and expected_order is None}
