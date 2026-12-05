# -*- coding: utf-8 -*-
"""Web-Agent 下载产物 → ERP 自动导入 (2026-06-12 用户拍板"全部一次性打通")。

职责:
- run_ingest: 扫共享 output 目录, 按子目录分类 → 调既有导入器入库;
  防重靠 imported_files.file_hash (同文件只导一次); 加密发货报表标「待口令」;
  余额截图归档标「截图待读数」(待企业号 API 上线/OCR 确认队列)。
- orchestrate: 按更新间隔触发 Web-Agent 任务(串行, 等 job 完成) → 收尾 run_ingest
  → 飞书汇总。登录态缺失/超时的任务标「待人工」, 绝不无限重试 (交接方案 §7.6)。

更新间隔 (用户拍板): 订单默认 1 天；手动编排的余额/流水默认 3 天、settings 可改。
每日 20:30 财务班次使用 force_finance=True，仍会强制刷新当天余额和流水。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.import_file import ImportedFile
from app.models.marketing import PromotionFlow
from app.services import import_storage, settings_service, web_agent_service, yulibao_service

_log = logging.getLogger("panse.agent_ingest")

OUTPUT_DIR = Path(os.environ.get("AGENT_OUTPUT_DIR", "/app/agent_output"))

# settings 键
KEY_INTERVAL_ORDERS = "web_agent_interval_orders"      # 天, 默认 1
KEY_INTERVAL_BALANCE = "web_agent_interval_balance"    # 天, 默认 3 (余额+流水)
KEY_STATE = "web_agent_state"                          # 各类别最近成功时间 JSON
KEY_LAST_INGEST = "web_agent_last_ingest"              # 最近一次扫描报告 JSON
KEY_ORCH_STATE = "web_agent_orch_state"                # 编排进行中状态 JSON
KEY_ORDER_QUOTA_RESULT = "taobao_order_quota_last_result"  # 最近订单导出前提额核验（不含敏感内容）
KEY_SCAN_RESULTS = "web_agent_scan_last_results"        # 扫码续跑逐任务结果 JSON（不含凭证）
KEY_SHIPPING_PASSWORD_RESULT = "taobao_shipping_pwd_last_result"  # 最近口令匹配结果（不含口令）
STATE_MAIN_ALIPAY_FLOW = "alipay_main_flow"
MAIN_ALIPAY_FLOW_TASK = "alipay_main"
STATE_FINANCE_TASK_SUCCESS = "finance_task_success"
STATE_ENTERPRISE_ALIPAY_FLOW = "alipay_enterprise_flow"
STATE_ENTERPRISE_ALIPAY_NO_DATA_DAYS = "alipay_enterprise_no_data_days"
FINANCE_BROWSER_FLOW_TASKS = (
    "wechat_bill",
    "wanxiangtai",
    "wanshifu",
    MAIN_ALIPAY_FLOW_TASK,
)
FINANCE_EXPORT_TASKS = {"wechat_bill", "wanxiangtai", "wanshifu"}
ORDER_PULL_EXPECTED_ARTIFACT_COUNT = 3
ORDER_PULL_REQUIRED_ROLES = frozenset({"orders", "sales_detail", "shipping"})

_OOXML_ENCRYPTED_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")

# 编排任务分组 (Web-Agent 任务 id, 见 Panse-Web-Agent app/tasks/definitions.py)
ORDERS_TASKS = ["taobao_orders"]
BALANCE_FLOW_TASKS = [
    "wechat_bill", "wanxiangtai", "wanshifu",
    "bal_taobao_aggregate", "bal_ads", "bal_wanshifu",
    # 主力号(8812 个人号)余额: 进自动编排 (用户拍板 2026-06-20「以后都要自动」)。
    #   下方 orchestrate 的 has_session 闸门保证: 登录态有效才跑(直接截图, 不弹码);
    #   登录态失效则跳过 + 记入待扫清单 + 飞书提示(绝不无人时弹码挂起) → 真·自动又不误弹。
    "bal_alipay_main",
    # 企业号(9a) 余额走官方 API, 每次编排已用 refresh_alipay_balances 精确刷, 永不浏览器扫码。
]
# 暂不编排的外部账单；主力号支付宝流水已走每日任务。
SKIPPED_TASKS = {
    "alipay_9a": "支付宝企业号流水: 等官方 API 审核上线后走 API, 不走浏览器",
    "logistics_bill": "物流账单: 待提供承运商入口",
}

_orch_lock = threading.Lock()
_scan_lock = threading.Lock()

KEY_PENDING_SCAN = "web_agent_pending_scan"   # 待扫码任务 id 列表 (JSON)

# Web-Agent 支付宝账号名 → ERP 账户余额表 account_name (企业号走 API 精确取数)
ALIPAY_ACCT_MAP = {"企业号": "支付宝-企业账号"}


def get_pending_scans(db: Session) -> list:
    try:
        lst = json.loads(settings_service.get(db, KEY_PENDING_SCAN) or "[]")
        return lst if isinstance(lst, list) else []
    except json.JSONDecodeError:
        return []


def _add_pending_scan(db: Session, task_id: str) -> None:
    lst = get_pending_scans(db)
    if task_id not in lst:
        lst.append(task_id)
        settings_service.set_value(db, KEY_PENDING_SCAN, json.dumps(lst),
                                   description="自动取数: 待用户扫码的任务")
        db.commit()


def _remove_pending_scan(db: Session, task_id: str) -> None:
    """登录已验证或任务已不再需要人工输入时，清除历史扫码残留。"""
    lst = get_pending_scans(db)
    remain = [item for item in lst if item != task_id]
    if remain != lst:
        settings_service.set_value(
            db,
            KEY_PENDING_SCAN,
            json.dumps(remain),
            description="自动取数: 待用户扫码的任务",
        )
        db.commit()


def get_scan_results(db: Session) -> dict:
    try:
        value = json.loads(
            settings_service.get(db, KEY_SCAN_RESULTS, env_fallback=False) or "{}"
        )
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def get_shipping_password_result(db: Session) -> dict:
    """返回最近口令匹配结果；只含状态、文件名和错误原因，不含口令。"""
    try:
        value = json.loads(
            settings_service.get(
                db, KEY_SHIPPING_PASSWORD_RESULT, env_fallback=False,
            ) or "{}"
        )
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def get_order_quota_result(db: Session) -> dict:
    """最近一次淘宝订单导出前的额度核验结果（仅状态/时间，不含页面或凭证）。"""
    try:
        value = json.loads(
            settings_service.get(
                db, KEY_ORDER_QUOTA_RESULT, env_fallback=False,
            ) or "{}"
        )
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


# 默认可扫码刷新的余额任务 (淘宝聚合一扫覆盖淘宝SSO的推广/万师傅)。
# 企业号余额走 API 不扫码; 主力号(8812 个人号)余额 bal_alipay_main 加入扫码流(用户拍板 2026-06-20):
# 该任务一直在 Web-Agent definitions.py(整页截图+OCR), 但 2026-06-12 改动把它移出触发清单后成了孤儿、
# 永不执行 → 主力号余额停在5月。回"扫码"后依次扫, 主力号QR在淘宝之后单独推(不混); 登录态有效则免扫直接截图。
# 余额仍只在用户回复“扫码”后执行；主力号流水则另按自然日自动编排。
DEFAULT_SCAN_TASKS = ["bal_taobao_aggregate", "bal_ads", "bal_wanshifu", "bal_alipay_main"]


def _task_run_variables(task_id: str, db: Session | None = None, *, on: date | None = None,
                        wait_scan: bool = False) -> dict:
    variables = {"wait_scan": True} if wait_scan else {}
    if task_id == MAIN_ALIPAY_FLOW_TASK:
        from sqlalchemy import func

        from app.models.finance import AlipayFlow

        target = on or date.today()
        start = target - timedelta(days=30)
        if db is not None:
            last = db.execute(
                select(func.max(AlipayFlow.transaction_time)).where(
                    AlipayFlow.account == "主力号"
                )
            ).scalar()
            if last:
                # 含最后一天做一日重叠，承接晚入账/状态变化；最终由流水唯一键增量去重。
                start = max(start, last.date())
        variables.update({
            "date_from": start.isoformat(),
            "date_to": target.isoformat(),
            "wait_scan": bool(wait_scan),
            "account_label": "支付宝主力账号",
        })
    return variables


def _main_alipay_artifacts() -> dict[str, tuple[int, int]]:
    """主力号流水下载产物快照；用于拦截 Web-Agent 的“空成功”。"""
    if not OUTPUT_DIR.exists():
        return {}
    out: dict[str, tuple[int, int]] = {}
    for path in OUTPUT_DIR.rglob("*"):
        if not path.is_file():
            continue
        parts = path.relative_to(OUTPUT_DIR).parts
        if (any("alipay" in part.lower() for part in parts)
                and any("主力" in part for part in parts)):
            stat = path.stat()
            out[str(path)] = (stat.st_mtime_ns, stat.st_size)
    return out


def _changed_main_alipay_artifacts(
    before: dict[str, tuple[int, int]] | None,
    after: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    """Return only artifacts created or replaced by the current scan run.

    The shared Agent output directory also contains historical Alipay exports.
    A current login recovery must never inherit those files' import failures.
    """
    current = after if after is not None else _main_alipay_artifacts()
    previous = before or {}
    return sorted(
        path for path, signature in current.items()
        if previous.get(path) != signature
    )


def _main_alipay_ingest_failure(result: dict | None) -> str | None:
    """Validate the scoped import result for one main-account export."""
    payload = result or {}
    errors = int(payload.get("errors") or 0)
    pending = int(payload.get("pending") or 0)
    if errors or pending:
        return (
            "主力号流水文件已下载，但未完成入库："
            f"失败 {errors} 份，待处理 {pending} 份"
        )
    if int(payload.get("scanned") or 0) < 1:
        return "主力号流水文件已下载，但本次文件清单未匹配到可入库文件"
    imported_rows = [
        item for item in (payload.get("files") or [])
        if item.get("category") == "alipay"
        and item.get("status") == "imported"
        and _is_main_alipay_path(Path(str(item.get("path") or "")))
    ]
    if not imported_rows:
        return "主力号流水文件已下载，但本次文件没有主力号成功入库证据"
    return None


def _job_downloads(job_result: dict) -> list[str]:
    """Normalize Web-Agent artifacts across direct and tiered task results."""
    candidates: list = list(job_result.get("downloads") or [])
    nested = job_result.get("result")
    if isinstance(nested, dict):
        candidates.extend(nested.get("downloads") or [])
        candidates.extend(nested.get("_downloads") or [])
    return list(dict.fromkeys(str(item) for item in candidates if item))


def new_order_batch_id(*, on: date | None = None) -> str:
    """Create one immutable business batch id for an order pull/recovery chain."""
    target = on or date.today()
    return f"orders-{target:%Y%m%d}-{uuid4().hex}"


def _normalize_order_report_role(value: object) -> str | None:
    text = str(value or "").strip().lower()
    aliases = {
        "orders": "orders",
        "order": "orders",
        "订单报表": "orders",
        "item_sales": "sales_detail",
        "items": "sales_detail",
        "sales_detail": "sales_detail",
        "宝贝销售明细报表": "sales_detail",
        "销售明细": "sales_detail",
        "shipping": "shipping",
        "发货报表": "shipping",
    }
    return aliases.get(text)


def _role_from_artifact_name(filename: str) -> str | None:
    """Compatibility fallback for old durable evidence and test fixtures."""
    name = Path(str(filename).replace("\\", "/")).name.lower()
    if "shipping" in name or name.startswith("exportorderlist"):
        return "shipping"
    if any(token in name for token in ("item_sales", "items", "sales_detail")):
        return "sales_detail"
    if "orders" in name or "order_master" in name:
        return "orders"
    return None


def _job_artifact_roles(job_result: dict) -> dict[str, str]:
    """Map Web-Agent report results to immutable artifact basenames."""
    payloads = [job_result]
    nested = job_result.get("result")
    if isinstance(nested, dict):
        payloads.append(nested)
    roles: dict[str, str] = {}
    for payload in payloads:
        for report in payload.get("reports") or []:
            if not isinstance(report, dict):
                continue
            role = _normalize_order_report_role(report.get("report"))
            if not role:
                continue
            for raw_path in report.get("downloads") or []:
                name = Path(str(raw_path).replace("\\", "/")).name
                if name:
                    roles[name] = role
    return roles


def _job_report_failures(job_result: dict) -> list[dict[str, object]]:
    """Keep bounded per-report failure stages from the Web-Agent result."""
    failures: list[dict[str, object]] = []
    payloads = [job_result]
    nested = job_result.get("result")
    if isinstance(nested, dict):
        payloads.append(nested)
    for payload in payloads:
        for report in payload.get("reports") or []:
            if not isinstance(report, dict) or report.get("ok"):
                continue
            raw_error = report.get("error")
            stage = None
            details: list[str] = []
            if isinstance(raw_error, dict):
                stage = str(raw_error.get("stage") or "unknown")[:40]
                raw_details = raw_error.get("details") or []
                if not isinstance(raw_details, (list, tuple)):
                    raw_details = [raw_details]
                details = [str(value)[:240] for value in raw_details[:3]]
            elif raw_error:
                details = [str(raw_error)[:240]]
            failures.append({
                "report": str(report.get("report") or "unknown")[:40],
                "stage": stage,
                "details": details,
            })
    return failures[:3]


def _job_shipping_password_delivery(job_result: dict) -> dict[str, object]:
    """提取淘宝“发送密码”的有限回执，不接收或记录密码本身。

    ``too_frequent`` 只能证明近期请求触发过，不能当作密码已送达；只有平台明确
    返回 ``sent=true`` 才记为已发送。该证据随订单任务状态持久化，便于区分
    “点击过”“平台接受”和“用户实际收到”。
    """
    payloads = [job_result]
    nested = job_result.get("result")
    if isinstance(nested, dict):
        payloads.append(nested)
    for payload in payloads:
        for report in payload.get("reports") or []:
            if not isinstance(report, dict):
                continue
            if str(report.get("report") or "") not in ("发货报表", "shipping"):
                continue
            raw = report.get("password_delivery")
            if not isinstance(raw, dict):
                continue
            reason = str(raw.get("reason") or "not_attempted")[:80]
            sent = bool(raw.get("sent")) and reason == "sent"
            return {
                "attempted": bool(raw.get("attempted")),
                "sent": sent,
                "reason": reason,
            }
    return {"attempted": False, "sent": False, "reason": "not_reported"}


def start_pending_scans(db: Session) -> dict:
    """用户在飞书提醒群回复“扫码”或从 ERP 启动后调用: 后台依次跑待扫任务。

    大二维码发到飞书提醒群并保持浏览器开等扫 ≤10分钟；扫成功的从待扫清单移除并扫描导入。
    没有记录的待扫任务时, 默认跑全部余额截图任务 (主动刷新登录态)。"""
    tasks = get_pending_scans(db) or list(DEFAULT_SCAN_TASKS)
    # 企业号支付宝永远只走官方 API, 滤掉任何残留的企业号扫码任务, 杜绝误发二维码 (2026-06-12)。
    tasks = [t for t in tasks if "alipay_9a" not in t]
    if not tasks:
        return {"started": False, "reason": "无待扫码任务 (支付宝企业号走 API, 不扫码)"}
    if not _scan_lock.acquire(blocking=False):
        return {"started": False, "reason": "已有扫码流程在进行中"}

    def _run() -> None:
        from app.database import SessionLocal
        d = SessionLocal()
        remain = list(tasks)
        try:
            done = []
            done_artifacts: dict[str, list[str]] = {}
            done_artifact_roles: dict[str, dict[str, str]] = {}
            failures: list[dict] = []
            scan_results = get_scan_results(d)
            order_batch = None
            if "taobao_orders" in tasks:
                order_batch = (
                    latest_order_pull_batch_id(d)
                    if hasattr(d, "execute") else None
                ) or new_order_batch_id(on=date.today())
            for tid in list(tasks):
                artifacts_before = (
                    _main_alipay_artifacts()
                    if tid == MAIN_ALIPAY_FLOW_TASK else None
                )
                r = web_agent_service.run_task(
                    d, tid, _task_run_variables(tid, d, wait_scan=True))
                failure_reason = ""
                if not r.get("job"):
                    failure_reason = str(
                        r.get("error") or r.get("reason") or "Web-Agent 未返回任务编号"
                    )
                else:
                    final = web_agent_service.wait_job(d, r["job"], timeout_s=720, poll_s=8)
                    status = (final.get("status") or "").lower()
                    job_result = final.get("result") or {}
                    result_ok = job_result.get("ok") is not False
                    downloads = _job_downloads(job_result)
                    no_data = bool(job_result.get("no_data"))
                    if tid == MAIN_ALIPAY_FLOW_TASK:
                        # Use the exact filesystem delta as the immutable
                        # current-run manifest.  The Web-Agent download field
                        # is not populated consistently for login recovery.
                        downloads = _changed_main_alipay_artifacts(artifacts_before)
                        has_artifact = bool(downloads)
                    elif tid == "taobao_orders" or tid in FINANCE_EXPORT_TASKS:
                        has_artifact = bool(downloads) or no_data
                    else:
                        has_artifact = True
                    if (status in ("done", "ok", "success")
                            and result_ok and has_artifact):
                        done.append(tid)
                        done_artifacts[tid] = downloads
                        done_artifact_roles[tid] = _job_artifact_roles(job_result)
                        scan_results[tid] = {
                            "status": "success",
                            "at": datetime.now().isoformat(timespec="seconds"),
                            "reason": None,
                        }
                    elif status in ("done", "ok", "success") and not result_ok:
                        failure_reason = str(
                            job_result.get("errors")
                            or job_result.get("reason")
                            or "Web-Agent 返回业务失败"
                        )
                        _log.warning(
                            "扫码续跑任务业务失败 %s: %s",
                            tid,
                            failure_reason,
                        )
                    elif status in ("done", "ok", "success"):
                        failure_reason = "扫码/登录步骤结束，但没有生成新的主力号流水文件"
                        _log.warning("扫码续跑任务空成功 %s：%s", tid, failure_reason)
                    else:
                        failure_reason = str(
                            final.get("error")
                            or final.get("note")
                            or job_result.get("errors")
                            or job_result.get("reason")
                            or f"Web-Agent 任务状态 {status or 'unknown'}"
                        )
                if failure_reason:
                    failure = {"task": tid, "reason": failure_reason[:300]}
                    failures.append(failure)
                    scan_results[tid] = {
                        "status": "failed",
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "reason": failure["reason"],
                    }
            main_alipay_ingest_result = None
            if MAIN_ALIPAY_FLOW_TASK in done:
                main_alipay_ingest_result = run_ingest(
                    d,
                    only_paths=done_artifacts.get(MAIN_ALIPAY_FLOW_TASK) or [],
                )
            ingest_result = run_ingest(d)   # 扫到的余额截图/淘宝报表一并导入
            order_ingest_result = None
            if "taobao_orders" in done:
                order_ingest_result = run_ingest(
                    d,
                    only_paths=done_artifacts.get("taobao_orders") or [],
                    artifact_roles=done_artifact_roles.get("taobao_orders") or {},
                    order_batch_id=order_batch,
                )
            main_alipay_failure = (
                _main_alipay_ingest_failure(main_alipay_ingest_result)
                if MAIN_ALIPAY_FLOW_TASK in done else None
            )
            if MAIN_ALIPAY_FLOW_TASK in done and main_alipay_failure:
                # Judge only the exact file(s) created by this recovery run.
                # Historical failures remain auditable in the broad ingest,
                # but cannot turn a successfully imported current file red.
                reason = main_alipay_failure
                done.remove(MAIN_ALIPAY_FLOW_TASK)
                failures.append({"task": MAIN_ALIPAY_FLOW_TASK, "reason": reason})
                scan_results[MAIN_ALIPAY_FLOW_TASK] = {
                    "status": "failed",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "reason": reason,
                }
            elif MAIN_ALIPAY_FLOW_TASK in done:
                scan_results[MAIN_ALIPAY_FLOW_TASK]["ingest"] = {
                    key: int((main_alipay_ingest_result or {}).get(key) or 0)
                    for key in ("scanned", "imported", "skipped_known", "pending", "errors")
                }
            if any(f.get("task") == MAIN_ALIPAY_FLOW_TASK for f in failures):
                from app.services import alipay_collection_audit
                alipay_collection_audit.after_collection(collection_failed=True)
            batch_artifacts = [
                Path(str(path).replace("\\", "/")).name
                for path in (done_artifacts.get("taobao_orders") or [])
            ]
            batch_artifacts = list(dict.fromkeys(
                name for name in batch_artifacts if name
            ))
            batch_roles = done_artifact_roles.get("taobao_orders") or {}
            batch_artifact_states: dict[str, str] = {}
            batch_role_check = {
                "ok": False,
                "roles": {},
                "missing_roles": sorted(ORDER_PULL_REQUIRED_ROLES),
                "duplicate_roles": {},
                "unknown_artifacts": [],
            }
            if "taobao_orders" in done:
                batch_artifact_states = taobao_artifact_states(
                    d, batch_artifacts, order_batch_id=order_batch,
                )
                batch_role_check = validate_order_pull_artifact_roles(
                    d,
                    batch_artifacts,
                    declared_roles=batch_roles,
                    order_batch_id=order_batch,
                )
            if ("taobao_orders" in done
                    and len(batch_artifacts) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT):
                reason = (
                    "订单拉取产物不完整："
                    f"预期 {ORDER_PULL_EXPECTED_ARTIFACT_COUNT} 份，"
                    f"实际 {len(batch_artifacts)} 份"
                )
                done.remove("taobao_orders")
                failures.append({"task": "taobao_orders", "reason": reason})
                scan_results["taobao_orders"] = {
                    "status": "failed",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "reason": reason,
                }
            elif "taobao_orders" in done and (order_ingest_result or {}).get("errors"):
                reason = (
                    "订单拉取产物角色或内容校验失败："
                    + "; ".join(
                        str((item.get("summary") or {}).get("error") or item.get("path") or "未知")
                        for item in (order_ingest_result.get("files") or [])
                        if item.get("status") == "error"
                    )
                )
                done.remove("taobao_orders")
                failures.append({"task": "taobao_orders", "reason": reason})
                scan_results["taobao_orders"] = {
                    "status": "failed",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "reason": reason,
                }
            elif "taobao_orders" in done and not batch_role_check["ok"]:
                reason = "订单三报表角色不完整或重复：" + json.dumps(
                    batch_role_check, ensure_ascii=False,
                )
                done.remove("taobao_orders")
                failures.append({"task": "taobao_orders", "reason": reason})
                scan_results["taobao_orders"] = {
                    "status": "failed",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "reason": reason,
                }
            elif "taobao_orders" in done:
                broken = {
                    name: status for name, status in batch_artifact_states.items()
                    if status not in {"imported", "pending_password"}
                }
                if broken:
                    reason = "订单拉取产物未完成入库：" + ", ".join(
                        f"{name}={status}" for name, status in broken.items()
                    )
                    done.remove("taobao_orders")
                    failures.append({"task": "taobao_orders", "reason": reason})
                    scan_results["taobao_orders"] = {
                        "status": "failed",
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "reason": reason,
                    }
            pending_before = get_pending_scans(d)
            pending_base = pending_before or list(tasks)
            remain = [t for t in pending_base if t not in done]
            settings_service.set_value(d, KEY_PENDING_SCAN, json.dumps(remain))
            settings_service.set_value(
                d,
                KEY_SCAN_RESULTS,
                json.dumps(scan_results, ensure_ascii=False),
                description="自动取数: 最近一次扫码续跑逐任务结果（不含凭证）",
            )
            d.commit()
            if done:
                # 扫码/重新登录续跑也必须补齐逐来源成功凭证；否则下一轮财务
                # 重试看不到本次成功，会再次拉起刚恢复的登录流程。
                state = _load_json(d, KEY_STATE)
                finance_markers = state.get(STATE_FINANCE_TASK_SUCCESS)
                if not isinstance(finance_markers, dict):
                    finance_markers = {}
                error_artifacts = {
                    Path(str(file_info.get("path") or "")).name
                    for file_info in (ingest_result.get("files") or [])
                    if file_info.get("status") == "error"
                }
                marked_at = datetime.now().isoformat(timespec="seconds")
                for task_id in done:
                    if task_id not in FINANCE_BROWSER_FLOW_TASKS:
                        continue
                    artifacts = done_artifacts.get(task_id) or []
                    if task_id in FINANCE_EXPORT_TASKS and not artifacts:
                        continue
                    if any(Path(path).name in error_artifacts for path in artifacts):
                        continue
                    finance_markers[task_id] = marked_at
                    if task_id == MAIN_ALIPAY_FLOW_TASK:
                        from app.services import interaction_notice_service as notices
                        notices.resolve(d, notices.ALIPAY_LOGIN)
                state[STATE_FINANCE_TASK_SUCCESS] = finance_markers
                _save_json(d, KEY_STATE, state)
                d.commit()
            if ("taobao_orders" in done
                    and len(batch_artifacts) == ORDER_PULL_EXPECTED_ARTIFACT_COUNT
                    and batch_role_check["ok"]
                    and all(
                        status == "imported"
                        for status in batch_artifact_states.values()
                    )
                    and not pending_shipping_password_files(
                        d,
                        on=date.today(),
                        artifact_names=batch_artifacts,
                    )):
                # A user-triggered scan is the continuation of the failed daily
                # pull.  Mark the complete three-report refresh only after the
                # Web-Agent returned ok=True and ingest has no unresolved file.
                state = _load_json(d, KEY_STATE)
                completed_at = datetime.now().isoformat(timespec="seconds")
                state["taobao_report"] = completed_at
                state["taobao_orders_complete"] = completed_at
                state["taobao_orders_complete_artifacts"] = batch_artifacts
                state["taobao_orders_complete_artifact_roles"] = batch_role_check["roles"]
                state["taobao_orders_complete_batch_id"] = order_batch
                state["taobao_orders_complete_business_date"] = date.today().isoformat()
                state["taobao_orders_complete_legacy_evidence"] = False
                _save_json(d, KEY_STATE, state)
                d.commit()
                # Finish the original business outcome immediately.  Pushed
                # markers make this idempotent when the scheduled retry runs.
                from app.services import order_delivery_completion_service

                order_delivery_completion_service.complete_recovered_order_delivery(
                    d,
                    source="manual_scan",
                    manifest=batch_artifacts,
                    order_batch_id=order_batch,
                    order_business_date=date.today().isoformat(),
                )
            if MAIN_ALIPAY_FLOW_TASK in done:
                state = _load_json(d, KEY_STATE)
                completed_at = datetime.now().isoformat(timespec="seconds")
                state[STATE_MAIN_ALIPAY_FLOW] = completed_at
                finance_markers = state.get(STATE_FINANCE_TASK_SUCCESS)
                if not isinstance(finance_markers, dict):
                    finance_markers = {}
                finance_markers[MAIN_ALIPAY_FLOW_TASK] = completed_at
                state[STATE_FINANCE_TASK_SUCCESS] = finance_markers
                _save_json(d, KEY_STATE, state)
                d.commit()
                # Only this account recovered. The shared flow pipeline closes
                # below, after ALL finance sources have persisted evidence.
            if done:
                # 余额扫码也要用已落库的逐账户日期关闭 waiting_input；否则虽然
                # 截图已成功，定时器仍会保留旧的“等待扫码”状态。这里只采信
                # AccountBalance/流水成功标记，不凭浏览器“done”猜测业务成功。
                try:
                    from app.services import scheduler

                    scheduler._reconcile_finance_success_from_persisted_evidence(d)
                except Exception:  # noqa: BLE001
                    d.rollback()
                    _log.exception("扫码成功后按落库证据关闭财务重试链失败")
            if failures:
                # 用户主动扫码后必须收到本次真实结果，不能只让旧定时器继续报
                # “需扫码”。失败任务仍留在待扫清单，方便处理后准确续跑。
                try:
                    from app.services import notify_service

                    labels = {
                        MAIN_ALIPAY_FLOW_TASK: "支付宝主力号流水",
                        "bal_alipay_main": "支付宝主力号余额",
                        "bal_taobao_aggregate": "淘宝聚合账户余额",
                        "bal_ads": "推广账户余额",
                        "bal_wanshifu": "万师傅余额",
                        "wanshifu": "万师傅账单",
                        "taobao_orders": "淘宝订单报表",
                    }
                    detail = "\n".join(
                        f"- {labels.get(item['task'], item['task'])}：{item['reason']}"
                        for item in failures
                    )
                    notify_service.notify(
                        d,
                        detail + (
                            "\n失败任务已保留；万师傅需确认淘宝授权，不是重新扫码。其他失败按上方具体原因处理。"
                            if any("授权" in item["reason"] for item in failures)
                            else "\n失败任务已保留；请在本飞书提醒群 @Panse System 回复“扫码”重试。"
                        ),
                        level="warn",
                        title="畔色 ERP | 扫码续跑未完成",
                        wechat_allowed=True,
                    )
                except Exception:  # noqa: BLE001
                    _log.exception("发送扫码续跑失败原因到微信Push失败")
        except Exception:  # noqa: BLE001
            _log.exception("扫码流程线程异常")
            d.rollback()
        finally:
            # 扫码续跑线程返回时已经没有仍在等待浏览器的 job。即使本轮失败，
            # 也只保留“待扫码”业务状态，不保留重型 Agent；用户再次回复“扫码”时
            # run_task 会通过轻量唤醒桥重新按需拉起。
            try:
                web_agent_service.request_stop(
                    d, reason="scan_continuation_finished"
                )
            except Exception:  # noqa: BLE001
                _log.warning("扫码续跑结束后请求关闭Web-Agent失败", exc_info=True)
            d.close()
            _scan_lock.release()

    threading.Thread(target=_run, name="web-agent-scan", daemon=True).start()
    return {"started": True, "tasks": tasks}


# ----------------------------- 工具 ----------------------------- #

def _get_int(db: Session, key: str, default: int) -> int:
    try:
        return int(settings_service.get(db, key) or default)
    except (TypeError, ValueError):
        return default


def _load_json(db: Session, key: str) -> dict:
    try:
        return json.loads(settings_service.get(db, key) or "{}")
    except json.JSONDecodeError:
        return {}


def _save_json(db: Session, key: str, data: dict) -> None:
    from app.json_utils import to_jsonable

    settings_service.set_value(
        db, key, json.dumps(to_jsonable(data), ensure_ascii=False)
    )


def _hash_exists(db: Session, file_hash: str) -> Optional[ImportedFile]:
    return db.execute(
        select(ImportedFile).where(ImportedFile.file_hash == file_hash)
        .order_by(ImportedFile.id.desc())
    ).scalars().first()


def _latest_shipping_password(db: Session) -> Optional[str]:
    """返回最近收到的发货报表口令。

    用户于 2026-07-27 确认：口令本身没有时间限制。时间戳只用于审计，不得按 60 分钟、
    24 小时或其他年龄拒绝口令。若口令与某份报表不匹配，解密会自然失败并保留待口令状态。
    """
    return settings_service.get(db, "taobao_shipping_pwd_latest", env_fallback=False) or None


def _report_to_dict(rep) -> dict:
    """导入器报告 (dataclass/dict) → 可 JSON 的摘要 (只留标量与短列表)。"""
    src = rep if isinstance(rep, dict) else dict(vars(rep))
    out = {}
    for k, v in src.items():
        if isinstance(v, (int, float, str, bool)) or v is None:
            out[k] = v
        elif k == "daily_reconciliation" and isinstance(v, list):
            out[k] = v[:31]
        elif isinstance(v, list):
            out[k] = [str(x)[:120] for x in v[:5]]
    return out


def summarize_order_changes(ingest: dict | None) -> dict:
    """Summarize actual order mutations from the reports imported in this run.

    ``updated`` is deliberately excluded: the Taobao import is an upsert and
    counts unchanged rows as updated.  Only inserted rows and real field
    changes determine whether this pull found new work.
    """
    result = {"inserted": 0, "status_changed": 0, "amount_changed": 0}
    for item in (ingest or {}).get("files") or []:
        if item.get("category") != "taobao_report" or item.get("status") != "imported":
            continue
        summary = item.get("summary") or {}
        for key in result:
            result[key] += int(summary.get(key) or 0)
    return result


def summarize_order_changes_since_last_complete(db: Session, ingest: dict | None = None) -> dict:
    """Include changes imported by an earlier partial attempt of today's pull.

    A three-report pull can import one valid report and then fail on a later
    report.  The retry will skip the already archived file by hash, so looking
    only at the retry's ``run_ingest`` result would incorrectly say there were
    no changes.  Archive summaries since the last completed pull are the
    durable source of truth.
    """
    from app.models.import_file import ImportedFile

    state = _load_json(db, KEY_STATE)
    marker = state.get("taobao_orders_complete")
    try:
        since = datetime.fromisoformat(str(marker)) if marker else datetime.combine(date.today(), datetime.min.time())
    except (TypeError, ValueError):
        since = datetime.combine(date.today(), datetime.min.time())
    rows = db.execute(
        select(ImportedFile.row_summary).where(
            ImportedFile.kind == "taobao",
            ImportedFile.created_at > since,
        )
    ).scalars().all()
    if not rows:
        return summarize_order_changes(ingest)
    result = {"inserted": 0, "status_changed": 0, "amount_changed": 0}
    for summary in rows:
        if not isinstance(summary, dict) or summary.get("agent_status") != "imported":
            continue
        for key in result:
            result[key] += int(summary.get(key) or 0)
    return result


def format_order_change_message(changes: dict | None) -> str:
    changes = changes or {}
    inserted = int(changes.get("inserted") or 0)
    status_changed = int(changes.get("status_changed") or 0)
    amount_changed = int(changes.get("amount_changed") or 0)
    if inserted == 0 and status_changed == 0 and amount_changed == 0:
        return "没有新增订单"
    parts = [
        f"新增订单 {inserted} 单" if inserted else "没有新增订单",
    ]
    if status_changed:
        parts.append(f"已有订单状态变化 {status_changed} 单")
    if amount_changed:
        parts.append(f"已有订单金额变化 {amount_changed} 单")
    return "；".join(parts)


def latest_order_pull_result(db: Session, *, on: date | None = None) -> dict:
    """Return today's last verified order-pull result, never a stale prior day."""
    target = (on or date.today()).isoformat()
    saved = _load_json(db, KEY_STATE).get("taobao_orders_last_result")
    if not isinstance(saved, dict) or saved.get("date") != target:
        return {}
    changes = {
        key: int(saved.get(key) or 0)
        for key in ("inserted", "status_changed", "amount_changed")
    }
    return {
        "date": target,
        "changes": changes,
        "message": saved.get("message") or format_order_change_message(changes),
    }


# ----------------------------- 分类导入 ----------------------------- #

def _classify(rel: Path) -> str:
    """相对路径 → 类别。子目录约定见 Web-Agent definitions.py output_subdir。"""
    parts = [p.lower() for p in rel.parts]
    if "balance" in parts:
        return "balance"
    if "taobao" in parts:
        return "taobao_report"
    if "聚合账单" in rel.parts:
        # Timeout/login screenshots are diagnostic evidence, not bill
        # workbooks.  Treating a PNG as settlement input raised BadZipFile and
        # polluted every later broad ingest with a false finance error.
        return (
            "settlement"
            if rel.suffix.lower() in {".xlsx", ".xls", ".csv", ".zip"}
            else "other"
        )
    if "wanxiangtai" in parts or "ads" in parts:
        return "promotion"
    if "wanshifu" in parts:
        return "wanshifu"
    if any("alipay" in p for p in parts):
        return "alipay"
    return "other"


def _is_main_alipay_path(path: Path) -> bool:
    """Web-Agent 的主力号产物固定放在 alipay/主力 下。"""
    return any("主力" in part for part in path.parts)


def _import_wanxiangtai_csv(db: Session, raw: bytes) -> dict:
    """万相台无界 CSV → PromotionFlow。
    列: 记账时间,交易日期,收支类型,交易类型,操作金额(元),操作后余额(元),备注
    sync_key = wxt:<记账时间>:<金额> 幂等; 收支类型 收入→充值 / 支出→支出。
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {"inserted": 0, "error": "空文件"}
    header = [h.strip() for h in lines[0].split(",")]

    def col(name_part: str) -> Optional[int]:
        for i, h in enumerate(header):
            if name_part in h:
                return i
        return None

    i_time, i_date = col("记账时间"), col("交易日期")
    i_io, i_kind = col("收支类型"), col("交易类型")
    i_amt, i_remark = col("操作金额"), col("备注")
    if i_time is None or i_amt is None:
        return {"inserted": 0, "error": f"表头不识别: {header}"}
    inserted = skipped = 0
    for ln in lines[1:]:
        cells = [c.strip() for c in ln.split(",")]
        if len(cells) <= max(i_time, i_amt) or not cells[i_amt]:
            continue
        sync_key = f"wxt:{cells[i_time]}:{cells[i_amt]}"
        if db.execute(select(PromotionFlow).where(
                PromotionFlow.sync_key == sync_key)).scalar_one_or_none():
            skipped += 1
            continue
        io_type = cells[i_io] if i_io is not None and i_io < len(cells) else ""
        kind = cells[i_kind] if i_kind is not None and i_kind < len(cells) else ""
        tdate = None
        if i_date is not None and i_date < len(cells) and cells[i_date]:
            try:
                tdate = date.fromisoformat(cells[i_date][:10])
            except ValueError:
                pass
        remark_parts = [kind]
        if i_remark is not None and i_remark < len(cells):
            remark_parts += [c for c in cells[i_remark:] if c]
        db.add(PromotionFlow(
            sync_key=sync_key,
            transaction_date=tdate,
            # 退余额(推广没扣完关闭后冻结金额退回)≠充值: 自动识别归"退余额", 后续冲减推广投入 (用户 2026-06-24 方案A)
            flow_type=(
                "退余额" if any(("退余额" in p or "退回余额" in p) for p in remark_parts)
                else ("充值" if io_type == "收入" else "支出")
            ),
            amount=Decimal(cells[i_amt].replace(",", "") or "0"),
            remark=" ".join(p for p in remark_parts if p)[:500] or None,
        ))
        inserted += 1
    return {"inserted": inserted, "skipped_duplicate": skipped}


# 余额截图文件夹名 → ERP AccountBalance.account_name (企业号走 API 不在此, 跳过)
_BAL_OCR_MAP = {
    "淘宝聚合": "淘宝聚合账户",
    "推广": "淘宝推广账户",
    "万师傅": "万师傅",
    "支付宝主力号": "主力号",   # 写用户实际用的账户名(原"支付宝-15824198812"对不上UI→OCR写了没人看见; 2026-06-20修)
}
_BAL_MAX = Decimal("5000000")   # 合理上限, 超过视为读错不写


def _ocr_balance_to_db(db: Session, path: Path, raw: bytes) -> tuple[str, str, dict]:
    """B1 (用户拍板 2026-06-12): 余额截图自动 OCR 读「可用余额」→ 置信且数字合理才写 AccountBalance;
    读不准/读不到 → 报异常(alert)、不写库(财务零损伤红线)。企业号走 API 不在此。"""
    from app.models.finance import AccountBalance
    erp_name = next((v for k, v in _BAL_OCR_MAP.items() if k in str(path)), None)
    if not erp_name:
        return ("account_balance", "pending_read",
                {"note": "余额截图已归档 — 未识别账户, 待人工确认"})

    def _flag(reason: str) -> None:
        try:
            from app.services import alert_service
            alert_service.upsert(db, kind="balance_ocr_uncertain", severity="warning",
                                 title=f"余额OCR读不准: {erp_name}",
                                 body=f"{reason} — 已归档未写库, 请人工核对截图后手填。文件: {path.name}",
                                 dedupe_key=f"balance_ocr:{erp_name}:{path.name}")
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()

    try:
        from app.services import vision_ocr_service
        r = vision_ocr_service.parse_balance_screenshot(db, raw, account_hint=erp_name)
    except Exception as e:  # noqa: BLE001 — OCR 不可用/失败: 归档待人工, 不阻断
        _flag(f"OCR 调用失败: {type(e).__name__}")
        return ("account_balance", "pending_read", {"account": erp_name, "note": "OCR失败, 待人工"})

    avail, conf = r.get("available"), (r.get("confidence") or "").lower()
    try:
        val = Decimal(str(avail)) if avail is not None else None
    except Exception:  # noqa: BLE001
        val = None
    # 读不准/读不到/不合理 → 不写, 报异常
    if val is None or conf != "high" or val < 0 or val > _BAL_MAX:
        _flag(f"读数={avail} 置信={conf}(需 high 且 0~{_BAL_MAX})")
        return ("account_balance", "pending_read",
                {"account": erp_name, "ocr": r, "note": "读不准, 已报异常待人工"})

    today = date.today()
    prev = db.execute(
        select(AccountBalance).where(AccountBalance.account_name == erp_name)
        .order_by(AccountBalance.period_year.desc(), AccountBalance.period_month.desc())
    ).scalars().first()
    row = db.execute(select(AccountBalance).where(
        AccountBalance.account_name == erp_name,
        AccountBalance.period_year == today.year,
        AccountBalance.period_month == today.month)).scalar_one_or_none()
    if row is None:
        row = AccountBalance(account_name=erp_name, period_year=today.year,
                             period_month=today.month,
                             account_no=(prev.account_no if prev else None),
                             opening_balance=(prev.closing_balance if prev else Decimal("0")))
        db.add(row)
    row.closing_balance = val
    row.as_of_date = today
    row.remark = f"OCR自动读数(可用余额 {val}, {r.get('label_found') or ''}) {today}"
    db.commit()
    return ("account_balance", "imported",
            {"account": erp_name, "balance": str(val), "note": "OCR自动读数已写库"})


def _order_source_time(db: Session, path: Path, raw: bytes):
    """Only retained agent output is a capture boundary, never upload/parse now.

    A previously archived hash retains its earliest observed time on recovery.
    Import provenance separately checks freshness and per-field monotonicity.
    """
    try:
        if not path.resolve().is_relative_to(OUTPUT_DIR.resolve()):
            return None
        observed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        prior = _hash_exists(db, hashlib.sha256(raw).hexdigest())
        if prior and prior.created_at:
            archived = prior.created_at
            if archived.tzinfo is None:
                archived = archived.replace(tzinfo=timezone.utc)
            observed = min(observed, archived)
        return observed
    except (OSError, ValueError):
        return None


def _import_one(db: Session, category: str, path: Path, raw: bytes) -> tuple[str, str, dict]:
    """单文件导入。返回 (归档kind, 状态, 摘要)。
    状态: imported / pending_password / pending_read / unsupported"""
    if category == "taobao_report":
        from app.services import taobao_order_import
        password = None
        if raw[:8] == _OOXML_ENCRYPTED_MAGIC:
            # 加密发货报表: 取最近口令解密。口令不按收到时间失效；没口令才标待口令。
            password = _latest_shipping_password(db)
            if not password:
                return ("taobao", "pending_password",
                        {"note": "加密发货报表 — 待淘宝发回与当前报表匹配的新口令，收到后自动解密"})
        rep = taobao_order_import.import_taobao_orders(db, path.name, raw, password=password,
            source_observed_at=_order_source_time(db, path, raw), source_kind='agent_download')
        errs = getattr(rep, "errors", None)
        if errs:
            # 口令不匹配/文件异常 → 仍标待口令 (不算系统错误, 等用户提供对应口令)
            if password and any("解密" in str(e) for e in errs):
                return ("taobao", "pending_password", {"note": str(errs[0])})
            return ("taobao", "error", _report_to_dict(rep))
        return ("taobao", "imported", _report_to_dict(rep))
    if category == "settlement":
        from app.services import settlement_import_service
        rep = settlement_import_service.import_bill(db, raw, source="agent")
        return ("settlement", "error" if rep.get("error") else "imported", _report_to_dict(rep))
    if category == "promotion":
        rep = _import_wanxiangtai_csv(db, raw)
        return ("promotion", "imported" if "error" not in rep else "unsupported", rep)
    if category == "wanshifu":
        import openpyxl
        from app.services import wanshifu_order_service
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        rep = wanshifu_order_service.import_workbook(db, wb)
        if rep.errors:
            return ("wanshifu_orders", "error", _report_to_dict(rep))
        return ("wanshifu_orders", "imported", _report_to_dict(rep))
    if category == "balance":
        return _ocr_balance_to_db(db, path, raw)
    if category == "alipay":
        # 企业号资金账单与个人版交易明细共用自动识别器；目录决定 ERP 账户归属。
        from app.services import alipay_import, tabular
        text = tabular.to_csv_text(raw, path.name)
        account = "主力号" if _is_main_alipay_path(path) else "企业号"
        rep = alipay_import.import_alipay_csv(db, text, account=account)
        if getattr(rep, "errors", None):
            return ("alipay", "error", _report_to_dict(rep))
        summary = _report_to_dict(rep)
        summary["account"] = account
        if account == "主力号":
            settings_service.set_value(
                db,
                "alipay_main_daily_reconciliation",
                json.dumps(
                    {
                        "checked_at": datetime.now().isoformat(timespec="seconds"),
                        "ok": summary.get("reconciliation_ok"),
                        "days": summary.get("daily_reconciliation") or [],
                    },
                    ensure_ascii=False,
                ),
                description="支付宝主力号流水逐日核对（仅 ERP 内部，不外发）",
            )
        return ("alipay", "imported", summary)
    return ("generic", "unsupported", {"note": "未识别类别, 仅归档"})


def refresh_alipay_balances(db: Session) -> list[dict]:
    """刷新支付宝普通余额，并把余利宝净转入作为独立资产余额计入。

    普通余额走官方 ``alipay.data.bill.balance.query`` 精确取数。该接口不含
    余利宝；当前应用未开通独立余利宝查询权限时，余利宝按已导入企业号
    资金账单中的申购、赎回和收益净额估算。两项分行保存，避免内部划转
    被重复算作经营收支。
    """
    from app.models.finance import AccountBalance
    out: list[dict] = []
    accts = web_agent_service.alipay_accounts(db)
    today = date.today()
    for acc in accts:
        erp_name = ALIPAY_ACCT_MAP.get(acc.get("name") or "")
        if not erp_name:
            continue
        r = web_agent_service.alipay_balance(db, acc.get("id"))
        raw = r.get("raw") or {}
        total = raw.get("total_amount") or r.get("balance")
        if not r.get("ok") or total is None:
            out.append({"account": erp_name, "error": r.get("msg") or r.get("error") or "无余额"})
        else:
            prev = db.execute(
                select(AccountBalance).where(AccountBalance.account_name == erp_name)
                .order_by(AccountBalance.period_year.desc(), AccountBalance.period_month.desc())
            ).scalars().first()
            row = db.execute(select(AccountBalance).where(
                AccountBalance.account_name == erp_name,
                AccountBalance.period_year == today.year,
                AccountBalance.period_month == today.month)).scalar_one_or_none()
            if row is None:
                row = AccountBalance(
                    account_name=erp_name, period_year=today.year, period_month=today.month,
                    account_no=(prev.account_no if prev else None),
                    opening_balance=(prev.closing_balance if prev else Decimal("0")))
                db.add(row)
            row.closing_balance = Decimal(str(total))
            row.as_of_date = today
            avail = raw.get("available_amount")
            frz = raw.get("freeze_amount")
            row.remark = (f"支付宝API精确取数: 可用{avail}+冻结{frz}=总{total} ({today})"
                          if avail is not None else f"支付宝API精确取数: {total} ({today})")
            out.append({"account": erp_name, "balance": str(total), "source": "api_exact"})

        # 余利宝不在普通余额 API 中。按资金账单重建独立资产余额；即使本轮
        # Web-Agent 离线，已入库的余利宝流水仍可安全刷新，不影响普通余额行。
        estimate = yulibao_service.refresh_estimated_balance(
            db, source_account=acc.get("name") or "企业号")
        if estimate.get("ok"):
            out.append({
                "account": estimate.get("account"),
                "balance": str(estimate.get("balance")),
                "as_of_date": str(estimate.get("as_of_date")),
                "source": "flow_estimate",
                "source_count": estimate.get("count"),
            })
        elif estimate.get("reason") == "negative_estimate":
            out.append({
                "account": yulibao_service.YULIBAO_ACCOUNT_NAME,
                "error": "余利宝净转入估算为负，保留原余额并等待人工核对",
                "estimate": estimate.get("balance"),
            })
        elif estimate.get("reason") == "missing_opening_checkpoint":
            out.append({
                "account": yulibao_service.YULIBAO_ACCOUNT_NAME,
                "error": "余利宝缺少可靠期初余额，已保留原余额，禁止把残缺流水从零累计",
                "reason": "missing_opening_checkpoint",
                "source_count": estimate.get("count"),
                "source_from": str(estimate.get("earliest_date")),
                "source_to": str(estimate.get("as_of_date")),
            })
        elif estimate.get("reason") != "no_yulibao_flows":
            out.append({
                "account": yulibao_service.YULIBAO_ACCOUNT_NAME,
                "error": "余利宝余额估算失败，已保留原余额",
                "reason": estimate.get("reason") or "unknown",
            })
    db.commit()
    return out


def refresh_alipay_daily(db: Session, *, account_name: str = "企业号",
                         max_days: int = 40) -> dict:
    """按天用官方 API 拉企业号 signcustomer 资金账单 (T+1), 补到昨天。

    官方 alipay.data.dataservice.bill.downloadurl.query 只给已结算的过去日/月, **不给当月整月**
    (传 bill_date=当月 → 40004 TYPE_NOT_SUPPORTED), 故逐日拉。下载落 NAS 共享 alipay_api/,
    随后 run_ingest 经 _import_one('alipay') 自动解析入库 (2026-06-15 接通)。按最近 max_days
    的逐日导入状态补缺口，而不是从“数据库最新流水日”向后续跑：后者会在某天失败、后续日成功后
    永久跳过失败日。成功日不重拉，缺失/失败日自动重试；流水导入本身仍幂等。"""
    from datetime import date, timedelta

    acc = next((a for a in web_agent_service.alipay_accounts(db)
                if (a.get("name") or "") == account_name), None)
    if not acc:
        return {"skip": f"无 {account_name} 账户配置"}
    aid = acc.get("id")
    today = date.today()
    start = today - timedelta(days=max_days)
    end = today - timedelta(days=1)   # T+1: 只到昨天 (当天还没结算)

    # 每个账单日看最新一条归档结果。文件名由 Web-Agent 固定为
    # 账单_signcustomer_YYYY-MM-DD.zip；旧的 error 记录不能被后来的日期掩盖。
    covered: set[date] = set()
    state = _load_json(db, KEY_STATE)
    raw_no_data = state.get(STATE_ENTERPRISE_ALIPAY_NO_DATA_DAYS)
    no_data_days = raw_no_data if isinstance(raw_no_data, dict) else {}
    # The official API can explicitly state that a settled day had no business
    # data.  That is durable coverage, not an error to retry every evening.
    for raw_day in no_data_days:
        try:
            bill_day = date.fromisoformat(str(raw_day))
        except ValueError:
            continue
        if start <= bill_day <= end:
            covered.add(bill_day)
    rows = db.execute(
        select(ImportedFile).where(
            ImportedFile.kind == "alipay",
            ImportedFile.original_filename.ilike("%signcustomer%"),
        ).order_by(ImportedFile.id.desc())
    ).scalars().all()
    seen_dates: set[date] = set()
    for row in rows:
        m = re.search(r"signcustomer[_-](\d{4}-\d{2}-\d{2})", row.original_filename or "")
        if not m:
            continue
        try:
            bill_day = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if bill_day in seen_dates:
            continue
        seen_dates.add(bill_day)
        summary = row.row_summary if isinstance(row.row_summary, dict) else {}
        if str(summary.get("agent_status") or "").lower() == "imported":
            covered.add(bill_day)

    out: dict = {"account": account_name, "from": str(start), "to": str(end),
                 "pulled": 0, "fail": 0, "no_data": 0,
                 "skipped_covered": 0,
                 "failures": []}
    d = start
    while d <= end:
        if d in covered:
            out["skipped_covered"] += 1
            d += timedelta(days=1)
            continue
        try:
            r = web_agent_service.alipay_bill(db, aid, "signcustomer", d.isoformat())
            if r.get("ok"):
                out["pulled"] += 1
            elif _is_explicit_alipay_no_business_data(r):
                out["no_data"] += 1
                no_data_days[d.isoformat()] = {
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "reason": "official_no_business_data",
                }
            else:
                out["fail"] += 1
                reason = _alipay_bill_error_reason(r)
                out["failures"].append({"date": d.isoformat(), "reason": reason})
        except Exception as exc:  # noqa: BLE001 - 单日失败不阻断
            out["fail"] += 1
            out["failures"].append({
                "date": d.isoformat(),
                "reason": f"{type(exc).__name__}: {exc}"[:240],
            })
        d += timedelta(days=1)
    # Bound the marker to the same recovery horizon.  A later real imported
    # file still wins naturally because both are treated as covered.
    state[STATE_ENTERPRISE_ALIPAY_NO_DATA_DAYS] = {
        raw_day: value
        for raw_day, value in no_data_days.items()
        if raw_day >= start.isoformat()
    }
    _save_json(db, KEY_STATE, state)
    return out


def _is_explicit_alipay_no_business_data(value: object) -> bool:
    """Accept only the official no-business-data response as zero-day proof."""
    if isinstance(value, dict):
        return any(_is_explicit_alipay_no_business_data(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_is_explicit_alipay_no_business_data(item) for item in value)
    return "请求的账单时间无业务数据" in str(value or "")


def _alipay_bill_error_reason(result: dict) -> str:
    for key in ("error", "msg", "sub_msg", "code", "sub_code"):
        if result.get(key):
            return str(result[key])[:240]
    return "账单接口未返回原因"


def reingest_pending_shipping(db: Session) -> dict:
    """Compatibility entry: only a registered exact target can consume a password."""
    from app.services.shipping_recovery_service import apply_password
    pwd = _latest_shipping_password(db)
    out = {"tried": 0, "imported": 0, "failed": 0, "updated": 0, "files": [], "scope_artifacts": []}
    if not pwd:
        return {**out, "status": "password_missing", "note": "尚未收到发货报表口令"}
    result = apply_password(db, pwd)
    if result is not None:
        return result
    return {**out, "status": "target_missing",
            "note": "未登记当前发货报表的精确路径和校验值，未尝试历史文件；请先登记本次文件"}


def _ingest_candidates(only_paths: Optional[list[str]] = None) -> list[Path]:
    """Resolve current-run Agent artifacts inside OUTPUT_DIR.

    Agent responses may contain a Windows/UNC absolute path while ERP mounts
    the same share at another path.  In that case the basename is resolved
    against the mounted output directory.  The fallback full scan remains for
    legacy/manual ingestion calls that have no run manifest.
    """
    # ``None`` means the legacy/manual full scan.  An explicit empty manifest
    # means the current Web-Agent run produced no files and must therefore scan
    # nothing.  Treating both values alike made a failed order export rescan the
    # entire historical archive and attach unrelated pending-password files to
    # the current batch.
    if only_paths is None:
        return sorted(OUTPUT_DIR.rglob("*"))
    found: dict[str, Path] = {}
    for raw_path in only_paths:
        raw_text = str(raw_path)
        raw = Path(raw_text)
        basename = raw_text.replace("\\", "/").rsplit("/", 1)[-1]
        candidates: list[Path] = []
        if raw.is_absolute():
            candidates.append(raw)
            if raw.is_file() and raw.resolve().is_relative_to(OUTPUT_DIR.resolve()):
                # An exact local receipt path must not resolve to a newer
                # same-name file from another date or batch.
                found[str(raw.resolve())] = raw
                continue
        else:
            candidates.append(OUTPUT_DIR / raw)
        if basename:
            candidates.append(OUTPUT_DIR / basename)
            candidates.extend(OUTPUT_DIR.rglob(basename))
        existing = [item for item in candidates if item.is_file()]
        if existing:
            chosen = max(existing, key=lambda item: item.stat().st_mtime)
            found[str(chosen.resolve())] = chosen
    return sorted(found.values(), key=lambda item: str(item))


def run_ingest(
    db: Session,
    *,
    only_paths: Optional[list[str]] = None,
    artifact_roles: Optional[dict[str, str]] = None,
    order_batch_id: str | None = None,
) -> dict:
    """Import current-run artifacts, or all unseen output files as fallback.

    For a scoped order pull, persist the immutable batch id and the report role
    on every artifact evidence row.  The role is checked against the workbook
    content before import; a disagreement is a hard batch error.
    """
    ingest_started_at = datetime.now(timezone.utc)
    main_audit_requested = any(
        _is_main_alipay_path(Path(str(p).replace("\\", "/"))) for p in (only_paths or [])
    )
    report: dict = {"scanned": 0, "imported": 0, "skipped_known": 0,
                    "pending": 0, "errors": 0, "files": []}
    _pending_pw_files: list[str] = []   # 本轮新下载、待新口令解密的加密发货报表
    if not OUTPUT_DIR.exists():
        report["error"] = f"共享目录不存在: {OUTPUT_DIR} (检查 compose 卷挂载)"
        if main_audit_requested:
            from app.services import alipay_collection_audit
            report["main_completeness"] = alipay_collection_audit.after_collection(collection_failed=True)
        return report
    state = _load_json(db, KEY_STATE)
    scoped_names = {
        Path(str(value).replace("\\", "/")).name
        for value in (only_paths or [])
        if str(value or "").strip()
    }
    for path in _ingest_candidates(only_paths):
        if not path.is_file() or path.name.startswith("_"):
            continue
        if path.suffix.lower() not in (".xlsx", ".xls", ".csv", ".zip", ".png"):
            continue
        rel = path.relative_to(OUTPUT_DIR)
        if rel.parts and rel.parts[0] == "agent_selftest":
            continue
        category = _classify(rel)
        report["scanned"] += 1
        try:
            raw = path.read_bytes()
        except OSError:
            if category != "alipay" or not _is_main_alipay_path(rel):
                raise
            main_audit_requested = True
            report["errors"] += 1
            report["files"].append({"path":str(rel), "category":category, "status":"error",
                                    "summary":{"error":"主力号账单无法读取"}})
            continue
        file_hash = hashlib.sha256(raw).hexdigest()
        expected_role = _normalize_order_report_role(
            (artifact_roles or {}).get(path.name)
        )
        detected_role = None
        if category == "taobao_report":
            from app.services import taobao_order_import

            detected_role = taobao_order_import.detect_report_role(path.name, raw)
        entry = {"path": str(rel), "category": category}
        if expected_role and detected_role and expected_role != detected_role:
            reason = (
                f"报表角色与内容不一致: 清单={expected_role}, 内容={detected_role}"
            )
            entry.update({
                "status": "error",
                "summary": {
                    "error": reason,
                    "agent_report_role_expected": expected_role,
                    "agent_report_role_detected": detected_role,
                    "automation_batch_id": order_batch_id,
                },
            })
            report["errors"] += 1
            report["files"].append(entry)
            continue
        effective_role = detected_role or expected_role
        # The batch id may only label artifacts returned by this Web-Agent
        # run. A broad fallback scan also sees historical Taobao files and must
        # never attach those files to the current business batch.
        batch_for_file = (
            order_batch_id
            if category == "taobao_report"
            and (
                expected_role is not None
                or (bool(scoped_names) and path.name in scoped_names and detected_role is not None)
            )
            else None
        )

        prior = _hash_exists(db, file_hash)
        prior_summary = (
            prior.row_summary if prior is not None and isinstance(prior.row_summary, dict) else {}
        )
        prior_status = str(prior_summary.get("agent_status") or "unknown").lower()
        # 支付宝解析失败必须允许在程序修复后自动重试。同一 hash 的成功文件仍照常跳过；
        # 其它类别保持原去重语义，避免加密报表等无新输入时反复尝试。
        retry_failed_alipay = (
            prior is not None and category == "alipay" and prior_status == "error"
        )
        # Earlier classifiers treated the master as address-only shipping.
        # Relabelling its archive is insufficient: run the corrected parser once,
        # retaining the old row as failure evidence.
        retry_misclassified_master = (
            prior is not None and category == "taobao_report"
            and expected_role == detected_role == "orders"
            and prior_summary.get("agent_report_role") == "shipping"
            and prior_status == "imported"
        )
        if category == "alipay" and _is_main_alipay_path(rel) and (prior is None or retry_failed_alipay):
            main_audit_requested = True
        if prior is not None and not retry_failed_alipay and not retry_misclassified_master:
            report["skipped_known"] += 1
            status = str(prior_summary.get("agent_status") or "unknown")
            summary = {
                **prior_summary,
                "agent_status": status,
                "agent_report_role": effective_role or prior_summary.get("agent_report_role"),
                "agent_report_role_expected": expected_role,
                "agent_report_role_detected": detected_role,
                "agent_report_role_source": (
                    "content" if detected_role else "agent_manifest" if expected_role else None
                ),
                "automation_batch_id": batch_for_file,
                "duplicate_for_batch": bool(batch_for_file),
            }
            # Same bytes may legitimately recur on a no-change day.  Preserve
            # a new audit row for this batch without importing the orders twice.
            if batch_for_file:
                res = import_storage.archive(
                    db,
                    content=raw,
                    original_name=path.name,
                    kind="taobao",
                    source="api",
                    row_summary=summary,
                )
                db.commit()
                entry["file_id"] = res.file.id
            entry.update({"status": status, "summary": summary})
            report["files"].append(entry)
            continue
        if retry_failed_alipay:
            report["retried_errors"] = report.get("retried_errors", 0) + 1
        try:
            kind, status, summary = _import_one(db, category, path, raw)
            summary["agent_status"] = status
            if category == "taobao_report":
                summary["agent_report_role"] = effective_role
                summary["agent_report_role_expected"] = expected_role
                summary["agent_report_role_detected"] = detected_role
                summary["agent_report_role_source"] = (
                    "content" if detected_role else "agent_manifest" if expected_role else None
                )
                summary["automation_batch_id"] = batch_for_file
            res = import_storage.archive(
                db, content=raw, original_name=path.name, kind=kind,
                source="api", row_summary=summary)
            db.commit()
            entry.update({"status": status, "summary": summary, "file_id": res.file.id})
            if status == "imported":
                report["imported"] += 1
                state[category] = datetime.now().isoformat(timespec="seconds")
                if category == "alipay" and _is_main_alipay_path(rel):
                    state[STATE_MAIN_ALIPAY_FLOW] = datetime.now().isoformat(timespec="seconds")
            else:
                report["pending"] += 1
                if status == "pending_password":
                    _pending_pw_files.append(path.name)
        except Exception as e:  # noqa: BLE001 - 单文件失败不阻断批量
            db.rollback()
            _log.warning("agent ingest 失败 %s", rel, exc_info=True)
            entry.update({"status": "error",
                          "summary": {"error": f"{type(e).__name__}: {e}"}})
            report["errors"] += 1
        report["files"].append(entry)
    # 主动提醒: 取数下载到加密发货报表却无口令 → 微信 Push 提醒；
    # 用户取得与当前报表匹配的新口令后，现有口令回调会调用 reingest_pending_shipping
    # 自动解密入库。每份加密文件归档后即 hash-known, 下轮不再 pending → 一份只提醒一次, 不刷屏。
    if _pending_pw_files:
        current_password = _latest_shipping_password(db)
        if current_password:
            # 现有口令曾成功不代表它能解密后来新导出的文件。把本次新文件的
            # 不匹配结果写成最新证据，并暂停无新输入就不可能成功的定时重试。
            # 口令本身不写日志、不写结果，也绝不以“超时/过期”描述。
            pending_files = pending_shipping_password_files(
                db, artifact_names=_pending_pw_files,
            )
            mismatch_reason = (
                "现有发货口令无法解密新报表（口令未过期，但与这些文件不匹配）："
                + ",".join(pending_files[:5] or _pending_pw_files[:5])
            )
            settings_service.set_value(
                db,
                KEY_SHIPPING_PASSWORD_RESULT,
                json.dumps({
                    "status": "password_mismatch",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "pending_files": pending_files,
                    "reason": mismatch_reason,
                }, ensure_ascii=False),
                description="最近发货报表口令匹配结果（不含口令）",
            )
            try:
                from app.services import automation_pipeline_service

                automation_pipeline_service.pause_for_input(
                    db, "order_delivery", mismatch_reason,
                )
            except Exception:
                _log.warning("发货报表口令不匹配后暂停订单重试失败", exc_info=True)
            db.commit()
        import os as _os
        if not _os.environ.get("PANSE_DISABLE_NOTIFY"):
            n = len(_pending_pw_files)
            if current_password:
                _msg = (
                    f"📦 新下载的 {n} 份加密发货报表与系统现有口令不匹配。"
                    "口令没有超时，但新报表需要其对应口令；系统已经请求淘宝向绑定手机或主账号发送密码。"
                    "收到后把『发货密码：xxxx』发给企业微信 ERP 应用，即会自动解密、入库并续推下单图。"
                )
            else:
                _msg = (
                    f"📦 取数下载到 {n} 份加密发货报表待解密。系统已经请求淘宝向绑定手机或主账号发送密码。"
                    "口令不按时间失效；收到后把『发货密码：xxxx』发给企业微信 ERP 应用，即会自动解密、入库并续推下单图。"
                )
            # 飞书订单群只保留下单图；运行状态和待口令提醒统一发微信 Push。
            try:
                from app.services import notify_service
                notify_service.notify(
                    db,
                    _msg,
                    level="warn",
                    title="畔色 ERP | 发货报表待口令",
                    wechat_allowed=True,
                )
            except Exception:
                _log.warning("发货报表待口令微信Push提醒失败", exc_info=True)
    # 联动消异常 (用户要求 2026-06-15): 本轮真有导入 → 立即跑流水匹配(回填 alipay_flow_no /
    # 翻工厂已付 / 建售后等, create_purchases=False 不兜底建采购避免噪音) + 全量复核销账,
    # 让"导入了对应记录就把异常消掉"即时生效, 不必等夜间调度。
    if report["imported"]:
        try:
            from app.services import (
                aftersales_payment_link_service,
                alipay_flow_router_service,
                exception_recheck_service,
            )
            alipay_flow_router_service.run_all(db, create_purchases=False)
            # 只扫本轮新入库的个人支付宝流水。精确类型+唯一订单
            # 才自动确认；送装/直达/退回/万师傅可能重复项只建候选。
            # 历史存量不会因一次新导入被突然改账。
            report["aftersales_payment_linkage"] = aftersales_payment_link_service.persist_scan(
                db,
                created_since=ingest_started_at,
                auto_confirm_safe=True,
                actor="automation:alipay-ingest",
            )
            db.commit()
            report["auto_resolved"] = exception_recheck_service.bulk_close_resolved(db)
            db.commit()
            # 工厂下单表自动并入新订单 (用户拍板 2026-06-15: 已付款/已发货/已签收, 去补单/退款, 幂等去重)
            from app.services import factory_order_service
            report["factory_sync"] = factory_order_service.sync_from_orders(db)
            db.commit()
        except Exception:  # noqa: BLE001 - 联动失败不影响导入结果
            db.rollback()
            _log.warning("ingest 后联动消异常失败", exc_info=True)
    state["last_ingest_at"] = datetime.now().isoformat(timespec="seconds")
    _save_json(db, KEY_STATE, state)
    _save_json(db, KEY_LAST_INGEST, report)
    db.commit()
    if main_audit_requested:
        from app.services import alipay_collection_audit
        main_files = [f for f in report["files"] if f.get("category") == "alipay"
                      and _is_main_alipay_path(Path(f["path"]))]
        report["main_completeness"] = alipay_collection_audit.after_collection(
            collection_failed=not main_files or any(f.get("status") != "imported" for f in main_files))
    if report["imported"]:
        # 定时订单/流水入库完成后，用独立 Session 做补单事实回填和全量对账；
        # 防抖器会合并同批连续更新，避免每个文件各跑一遍。
        try:
            from app.services import realtime_sync_service
            realtime_sync_service.trigger("agent-ingest")
        except Exception:
            _log.warning("agent ingest 后财务重算触发失败", exc_info=True)
    return report


# ----------------------------- 编排 ----------------------------- #

def _due(state: dict, category: str, interval_days: int, force: bool) -> bool:
    if force:
        return True
    last = state.get(category)
    if not last:
        return True
    try:
        return datetime.fromisoformat(last) <= datetime.now() - timedelta(days=interval_days)
    except ValueError:
        return True


def _due_today(state: dict, category: str, force: bool) -> bool:
    """按自然日调度，每天最多成功运行一次，不受上次运行时刻漂移影响。"""
    if force:
        return True
    last = state.get(category)
    if not last:
        return True
    try:
        return datetime.fromisoformat(last).date() < date.today()
    except (TypeError, ValueError):
        return True


def _order_pull_tasks(payload: dict | None) -> list[dict]:
    """Return structured task rows while tolerating legacy summary counters.

    Older catch-up runs stored ``tasks`` as an integer count.  Recovery code
    scans those durable rows together with the current manifest, so one legacy
    counter must not abort a new password callback after the report was already
    decrypted.
    """
    if not isinstance(payload, dict):
        return []
    raw = payload.get("tasks")
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, dict)]


def order_pull_artifact_names(payload: dict | None) -> list[str]:
    """Extract the exact three-report manifest from one order-pull result."""
    payload = payload or {}
    tasks = _order_pull_tasks(payload)
    if tasks and not any(item.get("task") == "taobao_orders" for item in tasks):
        return []  # Finance's global artifacts are not an order manifest.
    task = next(
        (
            item for item in _order_pull_tasks(payload)
            if item.get("task") == "taobao_orders"
            and str(item.get("status") or "").lower() in ("done", "ok", "success")
        ),
        None,
    )
    values = (
        (task or {}).get("artifacts")
        or payload.get("artifacts")
        or payload.get("manifest")
        or []
    )
    if not values:
        values = _job_downloads(payload)
    elif isinstance(values, (str, Path)):
        values = [values]
    elif not isinstance(values, (list, tuple, set)):
        values = []
    names: list[str] = []
    for value in values:
        name = Path(str(value).replace("\\", "/")).name
        if name and name not in names:
            names.append(name)
    return names


def order_pull_artifact_roles(payload: dict | None) -> dict[str, str]:
    """Return the durable filename -> role mapping for one pull result."""
    payload = payload or {}
    task = next(
        (
            item for item in _order_pull_tasks(payload)
            if item.get("task") == "taobao_orders"
            and str(item.get("status") or "").lower() in ("done", "ok", "success")
        ),
        None,
    )
    raw_roles = (
        (task or {}).get("artifact_roles")
        or payload.get("artifact_roles")
        or {}
    )
    roles: dict[str, str] = {}
    if isinstance(raw_roles, dict):
        for raw_name, raw_role in raw_roles.items():
            name = Path(str(raw_name).replace("\\", "/")).name
            role = _normalize_order_report_role(raw_role)
            if name and role:
                roles[name] = role
    # Compatibility is intentionally narrow: only explicit semantic fixture /
    # legacy names are inferred. New production pulls persist trusted roles.
    for name in order_pull_artifact_names(payload):
        inferred = _role_from_artifact_name(name)
        if inferred:
            roles.setdefault(name, inferred)
    return roles


def taobao_artifact_roles(
    db: Session,
    artifact_names: list[str],
    *,
    declared_roles: Optional[dict[str, str]] = None,
    order_batch_id: str | None = None,
) -> dict[str, str | None]:
    """Return each manifest artifact's latest trustworthy role evidence."""
    names = [
        Path(str(value).replace("\\", "/")).name
        for value in artifact_names
        if str(value or "").strip()
    ]
    declared = {
        Path(str(name).replace("\\", "/")).name: _normalize_order_report_role(role)
        for name, role in (declared_roles or {}).items()
    }
    rows = db.execute(
        select(ImportedFile)
        .where(
            ImportedFile.kind == "taobao",
            ImportedFile.original_filename.in_(set(names)),
        )
        .order_by(ImportedFile.id.asc())
    ).scalars().all()
    latest: dict[str, ImportedFile] = {}
    for row in rows:
        summary = row.row_summary if isinstance(row.row_summary, dict) else {}
        row_batch = str(summary.get("automation_batch_id") or "")
        name = str(row.original_filename)
        if order_batch_id:
            if row_batch == order_batch_id:
                latest[name] = row
            continue
        latest[name] = row

    out: dict[str, str | None] = {}
    for name in names:
        summary = (
            latest[name].row_summary
            if name in latest and isinstance(latest[name].row_summary, dict)
            else {}
        )
        persisted = _normalize_order_report_role(summary.get("agent_report_role"))
        out[name] = persisted or declared.get(name) or _role_from_artifact_name(name)
    return out


def validate_order_pull_artifact_roles(
    db: Session,
    artifact_names: list[str],
    *,
    declared_roles: Optional[dict[str, str]] = None,
    order_batch_id: str | None = None,
) -> dict:
    """Require exactly one orders, sales-detail and shipping artifact."""
    roles = taobao_artifact_roles(
        db,
        artifact_names,
        declared_roles=declared_roles,
        order_batch_id=order_batch_id,
    )
    by_role: dict[str, list[str]] = {role: [] for role in ORDER_PULL_REQUIRED_ROLES}
    unknown: list[str] = []
    for name, role in roles.items():
        if role in by_role:
            by_role[role].append(name)
        else:
            unknown.append(name)
    missing = sorted(role for role, values in by_role.items() if not values)
    duplicates = {
        role: values for role, values in by_role.items() if len(values) > 1
    }
    return {
        "ok": (
            len(artifact_names) == ORDER_PULL_EXPECTED_ARTIFACT_COUNT
            and not missing
            and not duplicates
            and not unknown
        ),
        "roles": roles,
        "missing_roles": missing,
        "duplicate_roles": duplicates,
        "unknown_artifacts": unknown,
    }


def order_pull_batch_id(payload: dict | None) -> str | None:
    """Read the immutable batch id from a pull result or its order task."""
    payload = payload or {}
    direct = str(payload.get("order_batch_id") or "").strip()
    if direct:
        return direct
    task = next(
        (
            item for item in _order_pull_tasks(payload)
            if item.get("task") == "taobao_orders"
        ),
        None,
    )
    value = str((task or {}).get("order_batch_id") or "").strip()
    return value or None


def latest_order_pull_evidence(db: Session, *, on=None, resolved_artifacts=None) -> dict:
    """Return the newest durable order-pull evidence for one business day."""
    target = on or date.today()
    candidates: list[tuple[datetime, dict]] = []
    resolved = {Path(str(p).replace("\\", "/")).name for p in (resolved_artifacts or [])}
    resolved_batches = set()
    if resolved:
        rows = db.execute(select(ImportedFile).where(
            ImportedFile.kind == "taobao", ImportedFile.original_filename.in_(resolved),
        ).order_by(ImportedFile.id.asc())).scalars().all()
        latest = {row.original_filename: row for row in rows}
        resolved_batches = {str((row.row_summary or {}).get("automation_batch_id"))
                            for row in latest.values()
                            if (row.row_summary or {}).get("automation_batch_id")}
    current = _load_json(db, KEY_ORCH_STATE)

    def _append(payload: dict, started_at) -> None:
        if not order_pull_batch_id(payload) and not any(
            item.get("task") == "taobao_orders" for item in _order_pull_tasks(payload)
        ):
            return
        if not started_at or not (
            order_pull_artifact_names(payload) or order_pull_batch_id(payload)
        ):
            return
        try:
            value = (
                started_at
                if isinstance(started_at, datetime)
                else datetime.fromisoformat(str(started_at))
            )
        except (TypeError, ValueError):
            return
        if value.tzinfo is not None:
            value = value.astimezone().replace(tzinfo=None)
        raw_business_date = str(payload.get("order_business_date") or "").strip()
        try:
            evidence_date = date.fromisoformat(raw_business_date) if raw_business_date else value.date()
        except ValueError:
            return
        if resolved:
            if not resolved.intersection(order_pull_artifact_names(payload)):
                return
            if resolved_batches and order_pull_batch_id(payload) not in resolved_batches:
                return
        if (resolved and on is None) or evidence_date == target:
            candidates.append((value, payload))

    _append(current, current.get("started_at"))
    recovered = _load_json(db, "web_agent_order_receipt_evidence")
    _append(recovered, recovered.get("started_at"))
    from app.models.scheduled_job import ScheduledJobRun

    rows = db.execute(
        select(ScheduledJobRun)
        .where(ScheduledJobRun.job_id.in_((
            "daily_0630_web_agent",
            "pull_catchup_30min",
            "order_delivery_recovery",
        )))
        .order_by(ScheduledJobRun.id.desc())
        .limit(50)
    ).scalars().all()
    for row in rows:
        if row.job_id == "order_delivery_recovery" and not any(
            task.get("task") == "taobao_orders" for task in _order_pull_tasks(row.result_summary or {})
        ):
            # A delivery callback records this batch too, but is not a new pull.
            # It must not supersede the immutable three-report evidence on retry.
            continue
        _append(row.result_summary or {}, row.started_at)
    # Adoption claims survive replacement of the single latest-receipt setting.
    # Reconstruct only an already adopted batch, with its immutable receipt hash.
    if resolved_batches:
        from app.models.settings import SystemSetting
        from app.services import order_job_adoption
        claims = db.execute(select(SystemSetting.key).where(
            SystemSetting.key.startswith("order_job_adoption_"),
            SystemSetting.is_secret.is_(False),
        )).scalars().all()
        for key in claims:
            claim = _load_json(db, key)
            identity = claim.get("identity") or {}
            if identity.get("order_batch_id") not in resolved_batches:
                continue
            try:
                receipt = order_job_adoption.validate(
                    OUTPUT_DIR, attempt=identity["order_attempt_id"],
                    receipt_sha256=identity["receipt_sha256"],
                    source_job_id=key.removeprefix("order_job_adoption_"),
                    business_date=identity["business_date"],
                )
                roles = {Path(a["path"]).name: a["role"] for a in receipt["artifacts"]}
                payload = {"started_at": receipt["started_at"], "manual_recovery": True,
                           "order_batch_id": identity["order_batch_id"],
                           "order_business_date": identity["business_date"],
                           "order_attempt_id": identity["order_attempt_id"],
                           "receipt_source": "order-runs/" + identity["order_attempt_id"] + ".json",
                           "tasks": [{"task": "taobao_orders", "status": "done",
                                      "artifacts": list(roles), "artifact_roles": roles}]}
                _append(payload, payload["started_at"])
            except (ValueError, OSError, KeyError, TypeError):
                return {"evidence_error": "invalid_adopted_order_receipt",
                        "order_batch_id": identity.get("order_batch_id"),
                        "order_business_date": identity.get("business_date")}
    if len({order_pull_batch_id(p) for _, p in candidates}) > 1 and resolved:
        return {"evidence_error": "ambiguous_resolved_order_batch"}
    if not candidates:
        return {}
    return max(candidates, key=lambda item: (item[0], bool(item[1].get("receipt_source"))))[1]


def recover_order_receipt(db: Session, *, on=None) -> dict:
    """Consume only the original batch's verified late terminal, never rerun export."""
    target = on or date.today()
    evidence = latest_order_pull_evidence(db, on=target)
    batch = order_pull_batch_id(evidence)
    attempt = str(evidence.get("order_attempt_id") or "")
    if not batch or not re.fullmatch(r"orders-\d{8}-[a-f0-9]{32}", batch):
        return {"recovered": False, "reason": "no_batch_receipt"}
    if not re.fullmatch(r"[a-f0-9]{32}", attempt):
        return {"recovered": False, "reason": "no_batch_receipt"}
    receipt_path = OUTPUT_DIR / "order-runs" / (attempt + ".json")
    if not receipt_path.is_file():
        return {"recovered": False, "reason": "order_export_receipt_missing"}
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (receipt.get("version") != 1 or receipt.get("order_batch_id") != batch
                or receipt.get("order_attempt_id") != attempt
                or receipt.get("order_business_date") != target.isoformat()):
            raise ValueError("receipt identity mismatch")
        if receipt.get("status") == "running":
            live = web_agent_service.order_receipt_status(db, attempt)
            if live.get("ok") is not True:
                return {"recovered": False, "reason": "order_export_owner_unavailable"}
            if (live.get("order_attempt_id") != attempt or live.get("order_batch_id") != batch
                    or live.get("order_business_date") != target.isoformat()):
                raise ValueError("live receipt identity mismatch")
            if live.get("status") == "running":
                return {"recovered": False, "reason": "order_export_running"}
            if live.get("status") == "done":
                # Atomic writer may have completed during our owner query.
                # Read fresh bytes on the next pass rather than use stale files.
                return {"recovered": False, "reason": "order_export_terminal_pending"}
            return {"recovered": False, "reason": "order_export_interrupted"
                    if live.get("status") == "interrupted" else "order_export_unknown"}
        if receipt.get("status") != "done":
            if receipt.get("artifacts"):
                return {"recovered": False, "reason": "order_export_partial"}
            return {"recovered": False, "reason": "order_export_" + str(receipt.get("status"))}
        files = receipt.get("artifacts") or []
        if len(files) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT:
            raise ValueError("receipt manifest incomplete")
        root = OUTPUT_DIR.resolve()
        paths, roles = [], {}
        for item in files:
            path = (root / item["path"]).resolve()
            relative = path.relative_to(root)
            if relative.parts[:2] != (target.isoformat(), "taobao"):
                raise ValueError("receipt artifact outside business date")
            if hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
                raise ValueError("receipt artifact hash mismatch")
            role = _normalize_order_report_role(item.get("report"))
            if not role or path.name in roles:
                raise ValueError("receipt role or filename invalid")
            roles[path.name] = role
            paths.append(str(path))
        if set(roles.values()) != {"orders", "shipping", "sales_detail"}:
            raise ValueError("receipt roles incomplete")
        # Repeated callbacks only read already bound records, never append or import again.
        states = taobao_artifact_states(db, list(roles), order_batch_id=batch)
        if any(status == "missing" for status in states.values()):
            result = run_ingest(db, only_paths=paths, artifact_roles=roles, order_batch_id=batch)
            if result.get("errors"):
                return {"recovered": False, "reason": "receipt_artifact_ingest_failed"}
        recovered = {
            "started_at": evidence.get("started_at") or receipt["started_at"],
            "order_batch_id": batch, "order_business_date": target.isoformat(),
            "order_attempt_id": attempt,
            "manual_recovery": bool(evidence.get("manual_recovery") or evidence.get("manual_pull")),
            "tasks": [{"task": "taobao_orders", "status": "done", "order_batch_id": batch,
                       "artifacts": list(roles), "artifact_roles": roles}],
            "receipt_source": str(receipt_path.relative_to(root)),
        }
        _save_json(db, "web_agent_order_receipt_evidence", recovered)
        db.commit()
        return {"recovered": True, "order_batch_id": batch}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {"recovered": False, "reason": "invalid_order_receipt", "detail": str(exc)[:200]}


def latest_order_pull_artifact_names(db: Session, *, on=None) -> list[str]:
    """Return the latest order pull's durable artifact manifest."""
    return order_pull_artifact_names(latest_order_pull_evidence(db, on=on))


def latest_order_pull_batch_id(db: Session, *, on=None) -> str | None:
    """Return today's active order recovery-chain batch id, if present."""
    return order_pull_batch_id(latest_order_pull_evidence(db, on=on))


def taobao_artifact_states(
    db: Session,
    artifact_names: list[str],
    *,
    order_batch_id: str | None = None,
) -> dict[str, str]:
    """Return each manifest file's latest durable ingest state."""
    names = {
        Path(str(value).replace("\\", "/")).name
        for value in artifact_names
        if str(value or "").strip()
    }
    if not names:
        return {}
    rows = db.execute(
        select(ImportedFile)
        .where(
            ImportedFile.kind == "taobao",
            ImportedFile.original_filename.in_(names),
        )
        .order_by(ImportedFile.id.asc())
    ).scalars().all()
    latest: dict[str, str] = {}
    for row in rows:
        summary = row.row_summary if isinstance(row.row_summary, dict) else {}
        row_batch = str(summary.get("automation_batch_id") or "")
        status = str(summary.get("agent_status") or "unknown")
        if order_batch_id:
            if row_batch == order_batch_id:
                latest[row.original_filename] = status
            continue
        latest[row.original_filename] = status
    return {name: latest.get(name, "missing") for name in sorted(names)}


def pending_shipping_password_files(
    db: Session, *, on=None, all_dates: bool = False, latest_only: bool = False,
    artifact_names: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """返回仍会阻塞指定订单拉取批次的加密发货报表。

    每次订单拉取都会保存本次三份下载物的精确清单。``artifact_names`` 非空时只
    检查该清单；其他批次留下的待口令文件继续保留审计，但不得污染本批次的新鲜度门。
    同一物理文件仍按哈希取最后状态，因此跨午夜补口令也能覆盖此前的待处理记录。

    默认只检查指定日期；``all_dates`` 用于口令回调跨午夜继续处理旧报表。
    """
    target = on or date.today()
    allowed_names = None
    if artifact_names is not None:
        allowed_names = {
            Path(str(name).replace("\\", "/")).name
            for name in artifact_names
            if str(name or "").strip()
        }
    rows = db.execute(
        select(ImportedFile)
        .where(ImportedFile.kind == "taobao")
        .order_by(ImportedFile.id.asc())
    ).scalars().all()

    def _aware(value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    # Group every retry/archive record of the same physical report.  The first
    # record owns the operational batch date; the last record is its current
    # resolution state.
    artifacts: dict[str, dict] = {}
    for row in rows:
        created_at = getattr(row, "created_at", None)
        if not created_at:
            continue
        key = row.file_hash or f"id:{row.id}"
        summary = row.row_summary or {}
        artifact = artifacts.get(key)
        if artifact is None:
            artifacts[key] = {
                "first": row,
                "latest": row,
                "shipping": summary.get("agent_status") == "pending_password",
                "names": {row.original_filename or ""},
            }
        else:
            artifact["latest"] = row
            artifact["shipping"] = bool(
                artifact["shipping"]
                or summary.get("agent_status") == "pending_password"
            )
            artifact["names"].add(row.original_filename or "")

    shipping = [item for item in artifacts.values() if item["shipping"]]

    def _batch_date(item: dict):
        # Database server defaults are UTC.  Compare by ERP local calendar
        # date so files received between 00:00 and 08:00 remain in today's
        # operational batch.
        return _aware(item["first"].created_at).astimezone().date()

    unresolved = []
    for item in shipping:
        latest_summary = item["latest"].row_summary or {}
        if latest_summary.get("agent_status") != "pending_password":
            continue
        day = _batch_date(item)
        if not all_dates and day != target:
            continue
        if allowed_names is not None and not (item["names"] & allowed_names):
            continue
        unresolved.append(item)

    if all_dates and latest_only and unresolved:
        newest = max(_batch_date(item) for item in unresolved)
        unresolved = [item for item in unresolved if _batch_date(item) == newest]
    unresolved.sort(key=lambda item: (item["first"].created_at, item["first"].id))
    return [
        item["latest"].original_filename or f"imported_file:{item['latest'].id}"
        for item in unresolved
    ]


def order_data_fresh(db: Session, *, on=None, not_before_hour: int | None = None) -> bool:
    """今日淘宝订单数据是否已刷新 = web_agent_state.taobao_report 日期 >= 今天。
    作自动推送的「新鲜度门」: 订单近3月全量取数成功(或当天有订单报表导入)才算新鲜 —
    防用隔夜旧数据把已关闭/已退款的单误推工厂群 (2026-07-07 关闭单误推根治)。"""
    from datetime import date as _date, datetime as _dt
    state = _load_json(db, KEY_STATE)
    # The 18:00 push gate requires proof that the complete 3-report pull
    # finished, not merely that one Taobao workbook happened to be imported.
    key = "taobao_orders_complete" if not_before_hour is not None else "taobao_report"
    tr = state.get(key)
    if not tr:
        return False
    try:
        refreshed_at = _dt.fromisoformat(tr)
        target_date = on or _date.today()
        business_date = str(state.get("taobao_orders_complete_business_date") or "")
        if not_before_hour is not None and business_date != target_date.isoformat():
            return False
        if refreshed_at.date() < target_date:
            return False
        if (not_before_hour is not None and refreshed_at.date() == target_date
                and refreshed_at.hour < not_before_hour):
            return False
        complete_artifacts = list(dict.fromkeys(
            Path(str(value).replace("\\", "/")).name
            for value in (state.get("taobao_orders_complete_artifacts") or [])
            if str(value or "").strip()
        ))
        batch_id = str(state.get("taobao_orders_complete_batch_id") or "").strip()
        legacy_evidence = bool(state.get("taobao_orders_complete_legacy_evidence"))
        declared_roles = state.get("taobao_orders_complete_artifact_roles") or {}
        if not_before_hour is not None and not batch_id and not legacy_evidence:
            return False
        if not_before_hour is not None:
            if len(complete_artifacts) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT:
                return False
            artifact_states = taobao_artifact_states(
                db,
                complete_artifacts,
                order_batch_id=None if legacy_evidence else batch_id,
            )
            if any(status != "imported" for status in artifact_states.values()):
                return False
            role_check = validate_order_pull_artifact_roles(
                db,
                complete_artifacts,
                declared_roles=declared_roles,
                order_batch_id=None if legacy_evidence else batch_id,
            )
            if not role_check["ok"]:
                return False
            if pending_shipping_password_files(
                db, on=target_date, artifact_names=complete_artifacts,
            ):
                return False
        return True
    except (ValueError, TypeError):
        return False


def finalize_order_pull_after_shipping_password(
    db: Session, *, on=None, not_before_hour: int = 18,
    now: datetime | None = None,
    resolved_artifacts: list[str] | None = None,
) -> dict:
    """口令补齐最后一份发货报表后，把本轮已完成的淘宝取数正式收口。

    ``taobao_orders_complete`` 原本只在 orchestrate 退出前、三份报表当场全部可导入时写入。
    加密发货报表通常要等用户稍后从飞书补口令，此时 orchestrate 已经结束；即使解密成功，
    新鲜度门仍会一直判旧，后续下单图补跑全部被拦住。

    resolved 文件定位原批次和业务日，三角色、归档 hash 与实际导入时间须一致。
    跨日补入只写原批次完成证据，不覆盖今日批次或伪造导入时间；不完整数据仍拒绝。
    """
    current = now or datetime.now()
    target = on or current.date()
    bound = latest_order_pull_evidence(db, on=on, resolved_artifacts=resolved_artifacts) if resolved_artifacts else {}
    if bound.get("evidence_error"):
        return {"completed": False, "reason": bound["evidence_error"],
                "order_batch_id": bound.get("order_batch_id"),
                "order_business_date": bound.get("order_business_date")}
    # The password importer has already consumed this exact manifest. Do not
    # recover/ingest today's unrelated batch before closing a historical one.
    recovery = {} if resolved_artifacts else recover_order_receipt(db, on=target)
    if recovery.get("reason") in ("invalid_order_receipt", "receipt_artifact_ingest_failed"):
        return {"completed": False, **recovery}
    newest = bound or latest_order_pull_evidence(db, on=target)
    resolved = {Path(str(p).replace("\\", "/")).name for p in (resolved_artifacts or [])}
    if newest:
        newest_task = next((t for t in _order_pull_tasks(newest)
                            if t.get("task") == "taobao_orders"), {})
        if str(newest_task.get("status") or "").lower() not in ("done", "ok", "success"):
            return {"completed": False, "reason": "current_order_pull_not_complete",
                    "order_batch_id": order_pull_batch_id(newest)}

    # KEY_ORCH_STATE 只保留“最近一次编排”，20:30 财务取数会覆盖 18:00 淘宝取数。
    # 因此先看内存态，找不到时再从不可覆盖的 ScheduledJobRun 历史取当天证据。
    evidence = newest or _load_json(db, KEY_ORCH_STATE)
    evidence_started_at = evidence.get("started_at")

    def _is_manual_recovery(payload: dict) -> bool:
        return bool(payload.get("manual_recovery") or payload.get("manual_pull"))

    def _business_date(payload: dict, started_at) -> date | None:
        raw = str(payload.get("order_business_date") or "").strip()
        if raw:
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
        try:
            value = (
                datetime.fromisoformat(str(started_at))
                if not isinstance(started_at, datetime)
                else started_at
            )
            return value.astimezone().date() if value.tzinfo else value.date()
        except (TypeError, ValueError):
            return None

    def _evidence_matches(payload: dict, started_at) -> bool:
        if not started_at:
            return False
        try:
            dt = (
                datetime.fromisoformat(str(started_at))
                if not isinstance(started_at, datetime)
                else started_at
            )
        except (TypeError, ValueError):
            return False
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        task = next(
            (t for t in _order_pull_tasks(payload) if t.get("task") == "taobao_orders"),
            None,
        )
        business_day = _business_date(payload, started_at)
        allowed_days = {_business_date(bound, bound.get("started_at"))} if bound else ({target} if on is not None else {
            current.date(), current.date() - timedelta(days=1),
        })
        return (
            business_day in allowed_days
            and business_day <= current.date()
            and (not resolved or bool(resolved.intersection(order_pull_artifact_names(payload))))
            # Scheduled pulls remain restricted to the approved evening
            # window. A durable user-triggered recovery may run earlier.
            and (_is_manual_recovery(payload) or dt.hour >= not_before_hour)
            and (task or {}).get("status", "").lower() in ("done", "ok", "success")
        )

    if not _evidence_matches(evidence, evidence_started_at):
        from app.models.scheduled_job import ScheduledJobRun

        rows = db.execute(
            select(ScheduledJobRun)
            .where(ScheduledJobRun.job_id.in_((
                "daily_0630_web_agent",
                "pull_catchup_30min",
                "order_delivery_recovery",
            )))
            .order_by(ScheduledJobRun.id.desc())
            .limit(30)
        ).scalars().all()
        matched = next(
            (
                row
                for row in rows
                if _evidence_matches(row.result_summary or {}, row.started_at)
            ),
            None,
        )
        if matched is None:
            return {"completed": False, "reason": "missing_current_order_pull_evidence"}
        evidence = matched.result_summary or {}
        evidence_started_at = matched.started_at

    evidence_target = _business_date(evidence, evidence_started_at)
    if evidence_target is None:
        return {"completed": False, "reason": "order_business_date_missing"}
    target = evidence_target

    order_task = next(
        (t for t in _order_pull_tasks(evidence) if t.get("task") == "taobao_orders"),
        None,
    )
    if (order_task or {}).get("status", "").lower() not in ("done", "ok", "success"):
        return {"completed": False, "reason": "taobao_orders_task_not_complete"}
    batch_artifacts = order_pull_artifact_names(evidence)
    declared_roles = order_pull_artifact_roles(evidence)
    if len(batch_artifacts) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT:
        return {
            "completed": False,
            "reason": "order_pull_manifest_incomplete",
            "expected": ORDER_PULL_EXPECTED_ARTIFACT_COUNT,
            "actual": len(batch_artifacts),
            "artifacts": batch_artifacts,
        }
    batch_id = order_pull_batch_id(evidence)
    legacy_evidence = not bool(batch_id)
    if not batch_id:
        material = target.isoformat() + "\n" + "\n".join(sorted(batch_artifacts))
        batch_id = "legacy-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
    if pending_shipping_password_files(
        db,
        on=target,
        artifact_names=batch_artifacts,
    ):
        return {"completed": False, "reason": "shipping_password_still_pending"}
    batch_states = taobao_artifact_states(
        db,
        batch_artifacts,
        order_batch_id=None if legacy_evidence else batch_id,
    )
    if any(
        status != "imported" for status in batch_states.values()
    ):
        return {
            "completed": False,
            "reason": "order_pull_artifacts_not_imported",
            "artifact_states": batch_states,
        }
    role_check = validate_order_pull_artifact_roles(
        db,
        batch_artifacts,
        declared_roles=declared_roles,
        order_batch_id=None if legacy_evidence else batch_id,
    )
    if not role_check["ok"]:
        return {
            "completed": False,
            "reason": "order_pull_artifact_roles_invalid",
            "role_check": role_check,
        }

    state = _load_json(db, KEY_STATE)
    evidence_hour = 0 if _is_manual_recovery(evidence) else not_before_hour
    imported_times = {}
    if not legacy_evidence:
        receipt_hashes = {}
        attempt = str(evidence.get("order_attempt_id") or "")
        receipt_source = evidence.get("receipt_source") or (
            "order-runs/" + attempt + ".json" if re.fullmatch(r"[a-f0-9]{32}", attempt) else None
        )
        if receipt_source:
            try:
                receipt_path = (OUTPUT_DIR / receipt_source).resolve()
                receipt_path.relative_to((OUTPUT_DIR / "order-runs").resolve())
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if (receipt.get("version") != 1 or receipt.get("status") != "done" or receipt.get("order_batch_id") != batch_id
                        or receipt.get("order_business_date") != target.isoformat()
                        or receipt.get("order_attempt_id") != evidence.get("order_attempt_id")):
                    raise ValueError("receipt identity mismatch")
                receipt_artifacts = receipt.get("artifacts") or []
                if len(receipt_artifacts) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT:
                    raise ValueError("receipt manifest incomplete")
                for item in receipt_artifacts:
                    path = (OUTPUT_DIR / item["path"]).resolve()
                    relative = path.relative_to(OUTPUT_DIR.resolve())
                    if (relative.parts[:2] != (target.isoformat(), "taobao")
                            or path.name in receipt_hashes
                            or _normalize_order_report_role(item.get("role") or item.get("report")) != role_check["roles"].get(path.name)):
                        raise ValueError("receipt path or role mismatch")
                    if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                        raise ValueError("receipt artifact hash mismatch")
                    receipt_hashes[path.name] = item["sha256"]
                if set(receipt_hashes) != set(batch_artifacts):
                    raise ValueError("receipt manifest mismatch")
            except (ValueError, OSError, KeyError, TypeError):
                return {"completed": False, "reason": "invalid_order_receipt",
                        "order_batch_id": batch_id, "order_business_date": target.isoformat()}
        rows = db.execute(select(ImportedFile).where(
            ImportedFile.kind == "taobao", ImportedFile.original_filename.in_(batch_artifacts),
        ).order_by(ImportedFile.id.asc())).scalars().all()
        latest = {row.original_filename: row for row in rows
                  if (row.row_summary or {}).get("automation_batch_id") == batch_id}
        cn = timezone(timedelta(hours=8))
        window = datetime.combine(target, datetime.min.time()).replace(hour=evidence_hour, tzinfo=cn)
        actual_now = current.replace(tzinfo=cn) if current.tzinfo is None else current.astimezone(cn)
        for name in batch_artifacts:
            row = latest[name]
            stamp = row.created_at
            stamp = stamp.replace(tzinfo=timezone.utc) if stamp and stamp.tzinfo is None else stamp
            if (not stamp or not window <= stamp.astimezone(cn) <= actual_now
                    or not row.file_hash or (row.row_summary or {}).get("errors")
                    or (receipt_hashes and row.file_hash != receipt_hashes.get(name))):
                return {"completed": False, "reason": "batch_import_evidence_invalid",
                        "order_batch_id": batch_id, "order_business_date": target.isoformat()}
            imported_times[name] = stamp.isoformat()
    else:
        try:
            report_at = datetime.fromisoformat(str(state.get("taobao_report") or ""))
        except (TypeError, ValueError):
            return {"completed": False, "reason": "missing_imported_order_report"}
        if report_at.date() != target or report_at.hour < evidence_hour:
            return {"completed": False, "reason": "imported_order_report_outside_current_window"}

    completed_at = current.isoformat(timespec="seconds")
    state["taobao_orders_complete"] = completed_at
    if batch_artifacts:
        state["taobao_orders_complete_artifacts"] = batch_artifacts
    state["taobao_orders_complete_artifact_roles"] = role_check["roles"]
    state["taobao_orders_complete_batch_id"] = batch_id
    state["taobao_orders_complete_business_date"] = target.isoformat()
    state["taobao_orders_complete_legacy_evidence"] = legacy_evidence
    # Always retain batch-specific completion; an old day never paints today green.
    publish_current = target == current.date()
    if publish_current:
        active = latest_order_pull_evidence(db, on=target)
        publish_current = not order_pull_batch_id(active) or order_pull_batch_id(active) == batch_id
    if publish_current:
        _save_json(db, KEY_STATE, state)
    _save_json(db, "order_pull_completion_" + batch_id, {
        "completed_at": completed_at, "order_batch_id": batch_id,
        "order_business_date": target.isoformat(), "artifacts": batch_artifacts,
        "artifact_roles": role_check["roles"], "imported_at": imported_times,
    })
    db.commit()
    return {
        "completed": True,
        "completed_at": completed_at,
        "artifacts": batch_artifacts,
        "artifact_roles": role_check["roles"],
        "order_batch_id": batch_id,
        "order_business_date": target.isoformat(),
        "current_day_state_updated": publish_current,
        "imported_at": imported_times,
    }


def _refresh_order_ingest_after_password(db: Session, result: dict) -> None:
    """Reconcile a stale scan result with this batch's verified callback imports."""
    ingest = result.get("ingest") or {}
    if not ingest.get("pending") or ingest.get("errors"):
        return
    names = order_pull_artifact_names(result)
    batch = order_pull_batch_id(result)
    if not batch or len(names) != ORDER_PULL_EXPECTED_ARTIFACT_COUNT:
        return
    pending = [item for item in (ingest.get("files") or [])
               if item.get("status") in ("pending", "pending_password")
               and Path(str(item.get("path") or "").replace("\\", "/")).name in names]
    if not pending:
        return
    states = taobao_artifact_states(db, names, order_batch_id=batch)
    if set(states) != set(names) or any(value != "imported" for value in states.values()):
        return
    completion = finalize_order_pull_after_shipping_password(db, resolved_artifacts=names)
    if not completion.get("completed") or completion.get("order_batch_id") != batch:
        return
    # Keep the original scan as evidence; never erase an error or another batch's pending file.
    result["ingest_before_password_closeout"] = ingest
    pending_ids = {id(item) for item in pending}
    result["ingest"] = {
        **ingest,
        "pending": max(0, int(ingest["pending"]) - len(pending)),
        "files": [{**item, "status": "imported", "previous_status": item["status"],
                   "resolved_by": "verified_shipping_password_closeout"}
                  if id(item) in pending_ids else item for item in ingest.get("files", [])],
        "order_artifact_states": states,
        "pending_password_files": [path for path in ingest.get("pending_password_files", [])
                                   if Path(str(path).replace("\\", "/")).name not in names],
        "resolved_after_scan": len(pending),
    }
    result["order_pull_completion"] = completion


def orchestrate(db: Session, *, force: bool = False, quiet: bool = False,
                force_orders: bool = False, force_finance: bool = False,
                orders_only: bool = False,
                skip_tasks: set[str] | None = None,
                order_batch_id: str | None = None,
                order_business_date: date | None = None,
                manual_request_key: str | None = None) -> dict:
    """串行执行一次取数编排；调度、手动取数和补跑共用同一把锁。"""
    if not _orch_lock.acquire(blocking=False):
        return {
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "tasks": [],
            "pending_manual": [],
            "skipped": ["orchestrate_running"],
            "already_running": True,
        }
    try:
        return _orchestrate_locked(
            db, force=force, quiet=quiet,
            force_orders=force_orders, force_finance=force_finance,
            orders_only=orders_only, skip_tasks=skip_tasks,
            order_batch_id=order_batch_id,
            order_business_date=order_business_date,
            manual_request_key=manual_request_key)
    except Exception:
        try:
            web_agent_service.request_stop(
                db, reason="orchestration_failed"
            )
        except Exception:  # noqa: BLE001
            _log.warning("编排异常后请求关闭Web-Agent失败", exc_info=True)
        raise
    finally:
        _orch_lock.release()


def _orchestrate_locked(db: Session, *, force: bool = False, quiet: bool = False,
                        force_orders: bool = False, force_finance: bool = False,
                        orders_only: bool = False,
                        skip_tasks: set[str] | None = None,
                        order_batch_id: str | None = None,
                        order_business_date: date | None = None,
                        manual_request_key: str | None = None) -> dict:
    """每日编排: 探活 → 按更新间隔触发到期任务(串行) → 扫描导入 → 汇总。"""
    business_date = order_business_date or date.today()
    if (orders_only or force_orders) and not order_batch_id:
        order_batch_id = new_order_batch_id(on=business_date)
    out: dict = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "tasks": [], "pending_manual": [], "task_errors": [], "skipped": [],
    }
    # Explicit Feishu initiation stays attached to the original batch, including
    # a later password callback. Never infer a manual run from force_orders.
    if manual_request_key and orders_only:
        out.update(manual_recovery=True, manual_request_key=manual_request_key)
    if order_batch_id:
        out["order_batch_id"] = order_batch_id
        out["order_business_date"] = business_date.isoformat()
    from app.services import automation_pipeline_service

    pipeline = "order_delivery" if orders_only else (
        "balance_pull" if force_finance else "order_delivery"
    )
    automation_pipeline_service.record_stage(
        db, pipeline, "wake_requested", detail="NAS请求Windows按需启动Web-Agent"
    )
    db.commit()
    hb = web_agent_service.ensure_online(
        db,
        reason="scheduled_order_pull" if orders_only else "scheduled_finance_pull",
    )
    if not hb.get("online"):
        automation_pipeline_service.record_stage(
            db, pipeline, "agent_online", status="fail", detail=hb.get("error")
        )
        out["agent_offline"] = hb.get("error", "无法连接")
        out["ingest"] = run_ingest(db)   # Agent 掉线也把已有文件扫了
        out["yulibao_after_ingest"] = yulibao_service.refresh_estimated_balance(db)
        _save_json(db, KEY_ORCH_STATE, {**out, "running": False})
        db.commit()
        return out

    automation_pipeline_service.record_stage(
        db, pipeline, "agent_online", detail="Web-Agent已按需启动并通过认证探活"
    )
    db.commit()

    tasks_info = {t["id"]: t for t in (web_agent_service.list_tasks(db).get("tasks") or [])}
    state = _load_json(db, KEY_STATE)
    iv_orders = _get_int(db, KEY_INTERVAL_ORDERS, 1)
    iv_balance = _get_int(db, KEY_INTERVAL_BALANCE, 3)

    plan: list[str] = []
    if force_orders or (not force_finance and _due(state, "taobao_report", iv_orders, force)):
        plan += ORDERS_TASKS
    if "taobao_orders" in plan and not order_batch_id:
        order_batch_id = new_order_batch_id(on=business_date)
        out["order_batch_id"] = order_batch_id
        out["order_business_date"] = business_date.isoformat()
    finance_force = force or force_finance
    if (not orders_only and (_due(state, "settlement", iv_balance, finance_force)
            or _due(state, "balance", iv_balance, finance_force)
            or _due(state, "promotion", iv_balance, finance_force))):
        plan += BALANCE_FLOW_TASKS
    if not orders_only and _due_today(state, STATE_MAIN_ALIPAY_FLOW, finance_force):
        plan.append(MAIN_ALIPAY_FLOW_TASK)

    # 有限补跑只重试仍缺失的数据源。扫码后文件可能已经异步入库，若仍强制
    # 重跑整套财务任务，会把刚成功的支付宝会话再次拉到登录页并重复提醒扫码。
    if skip_tasks:
        plan = [task_id for task_id in plan if task_id not in skip_tasks]
        out["skipped"].extend(
            {"task": task_id, "reason": "today_data_already_fresh"}
            for task_id in sorted(skip_tasks)
        )
        # A failed attempt may have queued a Feishu "scan" action before the
        # asynchronously downloaded artifact was ingested.  Once today's data
        # is present, keeping that stale queue would make a later user reply
        # launch the login flow again even though no scan is needed.
        pending_scans = get_pending_scans(db)
        remaining_scans = [task_id for task_id in pending_scans if task_id not in skip_tasks]
        if remaining_scans != pending_scans:
            settings_service.set_value(
                db,
                KEY_PENDING_SCAN,
                json.dumps(remaining_scans),
                description="自动取数: 待用户扫码的任务",
            )
            db.commit()

    for task_id, reason in SKIPPED_TASKS.items():
        out["skipped"].append({"task": task_id, "reason": reason})

    # 支付宝企业号余额: 走官方 API 精确刷 — 每次编排都刷 (API 便宜, 无浏览器/无扫码,
    # 用户拍板 2026-06-12 企业号余额"每天刷"; 不受余额/流水的 3 天截图周期限制)。
    if not orders_only:
        try:
            out["alipay_balance"] = refresh_alipay_balances(db)
            state["alipay_balance"] = datetime.now().isoformat(timespec="seconds")
            _save_json(db, KEY_STATE, state)
            db.commit()
        except Exception as e:  # noqa: BLE001
            out["alipay_balance"] = [{"error": f"{type(e).__name__}: {e}"}]
    # 企业号流水: 按天官方API补到昨天(T+1), 落NAS共享; 下方 run_ingest 经 _import_one 自动入库。
    # 每轮都补(官方API便宜、无浏览器/无扫码); 解决"当月整月API取不了→流水停更"(2026-06-15)。
    if not orders_only:
        try:
            out["alipay_daily"] = refresh_alipay_daily(db)
        except Exception as e:  # noqa: BLE001
            out["alipay_daily"] = {"error": f"{type(e).__name__}: {e}"}

    today = date.today()
    orders_pull_complete = False
    main_alipay_task_succeeded = False
    run_artifacts: list[str] = []
    run_artifact_roles: dict[str, str] = {}
    for task_id in plan:
        info = tasks_info.get(task_id, {})
        if (task_id != MAIN_ALIPAY_FLOW_TASK
                and info and not info.get("has_session")):
            _add_pending_scan(db, task_id)
            out["pending_manual"].append(
                {"task": task_id, "reason": "登录态缺失 — 请到取数控制台重新扫码"})
            continue
        # 不传日期 (用户拍板 2026-06-12): 淘宝导出走"近3个月"全量, 每次刷新所有订单状态,
        # 避免按几天导漏掉中间某天的状态变化。Web-Agent 录制工作流本就无选日期步骤。
        variables = _task_run_variables(task_id, db, on=today)
        if task_id == "taobao_orders":
            variables.update(order_batch_id=order_batch_id,
                             order_business_date=business_date.isoformat(),
                             order_attempt_id=uuid4().hex)
            out["order_attempt_id"] = variables["order_attempt_id"]
        artifacts_before = (
            _main_alipay_artifacts()
            if task_id == MAIN_ALIPAY_FLOW_TASK else None
        )
        _save_json(db, KEY_ORCH_STATE, {
            **out,
            "running": True,
            "current": task_id,
        })
        db.commit()
        r = web_agent_service.run_task(db, task_id, variables)
        if not r.get("ok", True) or not r.get("job"):
            out["tasks"].append({"task": task_id, "status": "error",
                                 "error": r.get("error", "无 job id")})
            continue
        if task_id == "taobao_orders":
            _save_json(db, KEY_ORCH_STATE, {**out, "running": True, "current": task_id,
                "tasks": out["tasks"] + [{"task": task_id, "status": "running", "job_id": r["job"]}]})
            db.commit()
        # Deterministic three-report export includes platform generation waits;
        # its runtime is not the LLM agent_total_timeout_s setting.
        final = web_agent_service.wait_job(
            db, r["job"], timeout_s=5400 if task_id == "taobao_orders" else 1800,
        )
        status = (final.get("status") or "error").lower()
        job_result = final.get("result") or {}
        task_artifacts = _job_downloads(job_result)
        task_artifact_roles = _job_artifact_roles(job_result)
        run_artifacts.extend(task_artifacts)
        run_artifact_roles.update(task_artifact_roles)
        quota_evidence: dict = {}
        if task_id == "taobao_orders":
            quota = job_result.get("quota_bump") or {}
            quota_verified = bool(quota.get("ok")) and bool(
                quota.get("already_unlimited") or quota.get("verified_unlimited")
            )
            quota_state = (
                "already_unlimited" if quota.get("already_unlimited")
                else "verified_unlimited" if quota.get("verified_unlimited")
                else "not_verified"
            )
            quota_evidence = {
                "verified": quota_verified,
                "state": quota_state,
                "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "order_batch_id": order_batch_id,
                "order_business_date": business_date.isoformat(),
            }
            settings_service.set_value(
                db, KEY_ORDER_QUOTA_RESULT,
                json.dumps(quota_evidence, ensure_ascii=False),
                description="淘宝订单导出前最近一次解密额度核验（不含敏感内容）",
            )
        if status in ("done", "ok", "success") and job_result.get("ok") is False:
            status = "error"
            final = {**final, "error": job_result.get("errors") or "任务结果不完整"}
        if (task_id == MAIN_ALIPAY_FLOW_TASK
                and status in ("done", "ok", "success")
                and _main_alipay_artifacts() == artifacts_before):
            status = "error"
            final = {**final, "error": "任务完成但未生成支付宝主力账号流水文件"}
        item = {"task": task_id, "status": status, "job_id": r["job"]}
        report_failures = (
            _job_report_failures(job_result)
            if task_id == "taobao_orders" else []
        )
        if report_failures:
            item["report_failures"] = report_failures
        if job_result.get("no_data"):
            item["no_data"] = True
            item["message"] = str(job_result.get("message") or "本期无新增数据")[:200]
        if task_artifacts:
            item["artifacts"] = task_artifacts
        if task_artifact_roles:
            item["artifact_roles"] = task_artifact_roles
        if task_id == "taobao_orders" and order_batch_id:
            item["order_batch_id"] = order_batch_id
            item["order_business_date"] = business_date.isoformat()
            item["quota_verified"] = quota_evidence.get("verified", False)
            item["quota_state"] = quota_evidence.get("state", "not_verified")
            password_delivery = _job_shipping_password_delivery(job_result)
            item["shipping_password_delivery"] = password_delivery
            out["shipping_password_delivery"] = password_delivery
        requires_input = False
        if status in ("error", "failed", "timeout"):
            if report_failures:
                err = "; ".join(
                    f"{failure['report']}[{failure.get('stage') or 'unknown'}]:"
                    f"{','.join(failure.get('details') or [])}"
                    for failure in report_failures
                )
            else:
                err = str(final.get("error") or final.get("note") or "")
            item["error"] = err[:300]
            if any(marker in err for marker in (
                "需扫码", "扫码", "登录状态已失效", "需重新登录", "session_expired",
            )):
                requires_input = True
                # 登录/扫码需要用户输入：记入待处理清单，不在无人值守编排里
                # 继续盲跑。万师傅不是支付宝二维码，提示应准确要求重新登录。
                _add_pending_scan(db, task_id)
                reason = (
                    "登录状态已失效 — 请在本飞书提醒群 @Panse System 回复“扫码”；"
                    "选择店铺后台或支付宝后，在电脑弹出的窗口登录；登录后由原业务入口继续"
                    if any(marker in err for marker in (
                        "登录状态已失效", "需重新登录", "session_expired",
                    ))
                    else "需扫码 — 请在本飞书提醒群 @Panse System 回复“扫码”；"
                         "选择对应平台后在电脑弹出的窗口登录；其他平台请使用原专用入口"
                )
                out["pending_manual"].append(
                    {"task": task_id, "reason": reason})
            else:
                out["task_errors"].append(
                    {"task": task_id, "reason": f"任务{status}: {err[:120]}"})
        if not requires_input:
            # 任务已通过会话闸门并到达业务页面；即使后续下载/OCR失败，也不应
            # 继续把它伪装成“待扫码”，否则下一轮会错误暂停整条财务链。
            _remove_pending_scan(db, task_id)
        out["tasks"].append(item)
        if task_id == "taobao_orders":
            # Password replies can arrive during ingest or the long historical-order
            # supplement. Publish the actual export terminal before either starts;
            # task completion alone still cannot bypass the three-report import gate.
            _save_json(db, KEY_ORCH_STATE, {**out, "running": True, "current": "artifact_ingest"})
            _save_json(db, "web_agent_order_receipt_evidence", {**out, "running": True})
            db.commit()
        if (task_id == "taobao_orders"
                and status in ("done", "ok", "success")
                and item.get("artifacts")):
            orders_pull_complete = True
        if task_id == MAIN_ALIPAY_FLOW_TASK and status in ("done", "ok", "success"):
            main_alipay_task_succeeded = True

    out["ingest"] = run_ingest(
        db,
        only_paths=run_artifacts if orders_only else None,
        artifact_roles=run_artifact_roles or None,
        order_batch_id=order_batch_id,
    )
    out["artifacts"] = run_artifacts
    main_tasks = [t for t in out["tasks"] if t.get("task") == MAIN_ALIPAY_FLOW_TASK]
    if main_tasks and any(t.get("status") not in ("done", "ok", "success") or not t.get("artifacts") for t in main_tasks):
        from app.services import alipay_collection_audit
        out["main_completeness"] = alipay_collection_audit.after_collection(collection_failed=True)
    out["artifact_roles"] = run_artifact_roles
    automation_pipeline_service.record_stage(
        db,
        pipeline,
        "artifact_ingest",
        status="fail" if out["ingest"].get("errors") else "ok",
        detail=(
            f"导入{int(out['ingest'].get('imported') or 0)}份，"
            f"失败{int(out['ingest'].get('errors') or 0)}份，"
            f"待处理{int(out['ingest'].get('pending') or 0)}份"
        ),
        artifacts=run_artifacts,
    )
    # 余额 API 先于资金账单下载执行。导入完成后再重算一次余利宝，避免
    # 新增申购/赎回要多等一个自动化周期才进入可用资金。
    out["yulibao_after_ingest"] = yulibao_service.refresh_estimated_balance(db)
    db.commit()
    if "taobao_orders" in plan:
        out["order_changes"] = summarize_order_changes_since_last_complete(db, out["ingest"])
        out["order_message"] = format_order_change_message(out["order_changes"])
    main_alipay_ingest_failed = any(
        item.get("status") == "error"
        and "主力" in str(item.get("path") or "")
        and item.get("category") == "alipay"
        for item in out["ingest"].get("files", [])
    )
    if main_alipay_task_succeeded and not main_alipay_ingest_failed:
        # 即使导出内容与昨日完全相同（文件 hash 已见过），成功取数也算今日完成。
        latest_state = _load_json(db, KEY_STATE)
        latest_state[STATE_MAIN_ALIPAY_FLOW] = datetime.now().isoformat(timespec="seconds")
        _save_json(db, KEY_STATE, latest_state)
        db.commit()
    # 财务重试必须按来源复用今日已经完成的数据，而不是把一次总任务的
    # “执行过”当作全部成功。每个浏览器流水来源都有独立、可持久化的完成标记；
    # 导出类任务还必须真的返回文件，且该文件没有入库错误。
    latest_state = _load_json(db, KEY_STATE)
    finance_markers = latest_state.get(STATE_FINANCE_TASK_SUCCESS)
    if not isinstance(finance_markers, dict):
        finance_markers = {}
    error_artifacts = {
        Path(str(file_info.get("path") or "")).name
        for file_info in (out["ingest"].get("files") or [])
        if file_info.get("status") == "error"
    }
    marked_at = datetime.now().isoformat(timespec="seconds")
    for task in out.get("tasks") or []:
        task_id = str(task.get("task") or "")
        if task_id not in FINANCE_BROWSER_FLOW_TASKS:
            continue
        if str(task.get("status") or "").lower() not in ("done", "ok", "success"):
            continue
        artifacts = [str(path) for path in (task.get("artifacts") or []) if path]
        if (task_id in FINANCE_EXPORT_TASKS
                and not artifacts
                and not task.get("no_data")):
            continue
        if task_id == MAIN_ALIPAY_FLOW_TASK and main_alipay_ingest_failed:
            continue
        if any(Path(path).name in error_artifacts for path in artifacts):
            continue
        finance_markers[task_id] = marked_at
        if task_id == MAIN_ALIPAY_FLOW_TASK:
            from app.services import interaction_notice_service as notices
            notices.resolve(db, notices.ALIPAY_LOGIN)
    latest_state[STATE_FINANCE_TASK_SUCCESS] = finance_markers

    daily_flow = out.get("alipay_daily")
    enterprise_ingest_failed = any(
        item.get("status") == "error"
        and item.get("category") == "alipay"
        and "主力" not in str(item.get("path") or "")
        for item in (out["ingest"].get("files") or [])
    )
    if (isinstance(daily_flow, dict)
            and not daily_flow.get("error")
            and not daily_flow.get("skip")
            and int(daily_flow.get("fail") or 0) == 0
            and not enterprise_ingest_failed):
        latest_state[STATE_ENTERPRISE_ALIPAY_FLOW] = marked_at
    _save_json(db, KEY_STATE, latest_state)
    db.commit()
    order_batch_artifacts = order_pull_artifact_names(out)
    declared_order_roles = order_pull_artifact_roles(out)
    persistent_pending_password = pending_shipping_password_files(
        db,
        on=today,
        # Keep the password gate scoped to this immutable task manifest.  An
        # empty manifest must stay empty; falling back to ``None`` queries all
        # historical files and pollutes a zero-artifact failure with old rows.
        artifact_names=order_batch_artifacts,
    )
    out["ingest"]["pending_password_files"] = persistent_pending_password
    order_artifact_states = taobao_artifact_states(
        db, order_batch_artifacts, order_batch_id=order_batch_id,
    )
    out["ingest"]["order_artifact_states"] = order_artifact_states
    role_check = validate_order_pull_artifact_roles(
        db,
        order_batch_artifacts,
        declared_roles=declared_order_roles,
        order_batch_id=order_batch_id,
    )
    out["ingest"]["order_artifact_role_check"] = role_check
    order_batch_ready = (
        len(order_batch_artifacts) == ORDER_PULL_EXPECTED_ARTIFACT_COUNT
        and not out["ingest"].get("errors")
        and role_check["ok"]
        and all(
        status == "imported" for status in order_artifact_states.values()
        )
    )
    if (orders_pull_complete and order_batch_ready
            and not persistent_pending_password):
        latest_state = _load_json(db, KEY_STATE)
        completed_at = datetime.now().isoformat(timespec="seconds")
        latest_state["taobao_report"] = completed_at
        latest_state["taobao_orders_complete"] = completed_at
        latest_state["taobao_orders_complete_artifacts"] = order_batch_artifacts
        latest_state["taobao_orders_complete_artifact_roles"] = role_check["roles"]
        latest_state["taobao_orders_complete_batch_id"] = order_batch_id
        latest_state["taobao_orders_complete_business_date"] = business_date.isoformat()
        latest_state["taobao_orders_complete_legacy_evidence"] = False
        latest_state["taobao_orders_last_result"] = {
            "date": today.isoformat(),
            "message": out.get("order_message") or "没有新增订单",
            **(out.get("order_changes") or {}),
        }
        _save_json(db, KEY_STATE, latest_state)
        db.commit()

    # 取数「全部成功」(无待扫码/无失败任务) → 立刻补生成工厂下单图 (静默, 不推飞书; 推送仍按 18:00)。
    # 有报错/需扫码 → 跳过, 等今天重新扫码全部成功后再生成 (用户拍板 2026-06-17)。
    if orders_pull_complete:
        # Finance/login work may run in the same orchestration.  Its failure
        # must be recorded in its own pipeline, but cannot turn a verified
        # three-report order batch into a false order-delivery failure.
        all_ok = order_batch_ready and not persistent_pending_password
    else:
        # Finance-only and generic scans are not order-delivery evidence.
        # They may import data, but must never generate factory images.
        all_ok = False
    if all_ok:
        try:
            from app.services import order_sheet_archive_service
            out["order_sheets"] = order_sheet_archive_service.generate_pending(db)
        except Exception as e:  # noqa: BLE001
            out["order_sheets"] = {"error": f"{type(e).__name__}: {e}"}
    else:
        out["order_sheets"] = {"skipped": "取数未全部成功(有报错/需扫码), 等重新扫码全部成功后再生成下单图"}

    if orders_only or force_orders or "taobao_orders" in plan:
        # History is independent of today's immutable three-report/password gate.
        # Run after normal image generation so old orders cannot become new dispatches.
        try:
            from app.services import historical_order_daily
            out["historical_orders"] = historical_order_daily.run_daily(db)
        except Exception as exc:
            db.rollback()
            out["historical_orders"] = {"done": False, "error": f"{type(exc).__name__}: {exc}"[:500]}

    _refresh_order_ingest_after_password(db, out)
    out["finished_at"] = datetime.now().isoformat(timespec="seconds")
    _save_json(db, KEY_ORCH_STATE, {**out, "running": False})
    if out.get("manual_request_key"):
        # Finance may replace KEY_ORCH_STATE before the password arrives.
        _save_json(db, "web_agent_order_receipt_evidence", {**out, "running": False})
    db.commit()

    # 编排线程返回时已没有仍在运行的浏览器 job。待登录/待扫码只保留为 ERP
    # 状态；不让完整 Agent 空等。用户回复“扫码”时由轻量桥重新按需启动。
    try:
        web_agent_service.request_stop(db, reason="orchestration_finished")
    except Exception:  # noqa: BLE001
        _log.warning("编排完成后请求关闭Web-Agent失败", exc_info=True)

    # 飞书汇总 (复用机器人通道; 测试环境 PANSE_DISABLE_NOTIFY 静默; quiet=续跑补取数不刷屏)
    if not quiet:
        try:
            from app.services import notify_service
            ing = out["ingest"]
            text = (f"自动取数完成: 任务 {len(out['tasks'])} 个, "
                    f"新导入 {ing.get('imported', 0)} 份, 待人工 {len(out['pending_manual'])} 项。")
            if out["pending_manual"]:
                text += "\n待人工: " + "; ".join(
                    f"{p['task']}({p['reason'][:40]})" for p in out["pending_manual"][:5])
            notify_service.notify(db, text, level="info", title="畔色 ERP [自动取数日报]")
        except Exception:  # pragma: no cover
            pass
    return out


def start_orchestrate_async(*, force: bool = False) -> bool:
    """手动「立即取数」: 后台线程跑编排。已在跑返回 False。"""
    if not _orch_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        from app.database import SessionLocal
        db = SessionLocal()
        failed = False
        try:
            _orchestrate_locked(db, force=force)
        except Exception:  # noqa: BLE001
            failed = True
            _log.exception("web-agent 编排线程异常")
            db.rollback()
        finally:
            if failed:
                try:
                    web_agent_service.request_stop(
                        db, reason="orchestration_thread_failed"
                    )
                except Exception:  # noqa: BLE001
                    _log.warning("编排线程异常后请求关闭Web-Agent失败", exc_info=True)
            db.close()
            _orch_lock.release()

    threading.Thread(target=_run, name="web-agent-orchestrate", daemon=True).start()
    return True


def is_running() -> bool:
    if _orch_lock.acquire(blocking=False):
        _orch_lock.release()
        return False
    return True


def pull_orders_async(db: Session) -> dict:
    """手动「更新拉取订单」(订单页按钮): 后台触发淘宝订单近3月全量下载 + 导入。
    与全量取数共用锁, 避免并发。在线检查由调用方/端点做。"""
    if not _orch_lock.acquire(blocking=False):
        return {"started": False, "reason": "已有取数/拉单在进行中, 请稍候"}

    def _run() -> None:
        from app.database import SessionLocal
        d = SessionLocal()
        started_at = datetime.now()
        batch_id = new_order_batch_id(on=started_at.date())
        try:
            result = _orchestrate_locked(
                d,
                force=True,
                quiet=True,
                force_orders=True,
                orders_only=True,
                order_batch_id=batch_id,
                order_business_date=started_at.date(),
            )
            result["manual_recovery"] = True
            result["manual_pull"] = result.get("ingest") or {}
            _save_json(d, KEY_ORCH_STATE, {**result, "running": False})
            d.commit()
        except Exception as exc:  # noqa: BLE001
            _log.exception("手动拉单线程异常")
            d.rollback()
            _save_json(d, KEY_ORCH_STATE, {
                "running": False,
                "manual_recovery": True,
                "order_batch_id": batch_id,
                "order_business_date": started_at.date().isoformat(),
                "started_at": started_at.isoformat(timespec="seconds"),
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "tasks": [{
                    "task": "taobao_orders",
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }],
            })
            d.commit()
        finally:
            try:
                web_agent_service.request_stop(
                    d, reason="manual_order_pull_finished"
                )
            except Exception:  # noqa: BLE001
                _log.warning("手动拉单结束后请求关闭Web-Agent失败", exc_info=True)
            d.close()
            _orch_lock.release()

    threading.Thread(target=_run, name="web-agent-pull-orders", daemon=True).start()
    return {"started": True}
