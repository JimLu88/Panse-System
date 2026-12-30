"""Accept one completed Web-Agent main-account export. Caller owns the commit."""
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import PurePosixPath
import re
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from app.models.import_file import ImportedFile
from app.models.settings import SystemSetting
from app.services import (
    agent_ingest_service as ingest, alipay_collection_audit as audit, alipay_import,
    import_storage, interaction_notice_service as notices, tabular,
)

ZONE = ZoneInfo("Asia/Shanghai")


def _owner(body):
    accounts = re.findall(r"(?m)^账号:\[(\d+)\]\s*$", body[:300])
    if len(accounts) != 1 or not accounts[0].endswith("8812"):
        raise ValueError("主力号身份不匹配")
    return accounts[0]


def _confirm_owner(db, body):
    # Once a scan has been verified, compare full account identifiers in memory.
    # Never log them or copy them to a setting or chat message.
    owner = _owner(body)
    previous = ingest.get_scan_results(db).get(ingest.MAIN_ALIPAY_FLOW_TASK) or {}
    if previous.get("file_id"):
        archive = db.get(ImportedFile, previous["file_id"])
        if (not archive or archive.kind != "alipay"
                or (archive.row_summary or {}).get("account") != audit.ACCOUNT):
            raise ValueError("上次主力号凭据不可用")
        raw = import_storage.read(archive.stored_path)
        if (sha256(raw).hexdigest() != archive.file_hash
                or _owner(tabular.to_csv_text(raw, archive.original_filename)) != owner):
            raise ValueError("主力号与上次已验账单不一致")


def _download(meta, started):
    files = meta.get("downloads")
    if (meta.get("ok") is not True or meta.get("tier") != "personal-alipay"
            or not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], str)):
        raise ValueError("缺少唯一的主力号下载回执")
    first, last = (date.fromisoformat(meta[k]) for k in ("date_from", "date_to"))
    reported = PurePosixPath(files[0].replace("\\", "/"))
    suffix = reported.suffix
    parts = (last.isoformat(), "alipay", "主力", f"alipay_main_{first}_{last}{suffix}")
    if (reported.parts[-4:] != parts or ".." in reported.parts or suffix not in (".csv", ".zip")
            or not 0 <= (last - first).days <= 30
            or not datetime.fromtimestamp(started, ZONE).date() <= last <= datetime.now(ZONE).date()):
        raise ValueError("账单日期或目录不匹配")
    path = ingest.OUTPUT_DIR.joinpath(*parts)
    if path.resolve(strict=True) != ingest.OUTPUT_DIR.resolve().joinpath(*parts):
        raise ValueError("账单路径不匹配")
    before = path.stat()
    raw = path.read_bytes()
    after = path.stat()
    if (before.st_mtime_ns != after.st_mtime_ns or len(raw) != after.st_size
            or after.st_mtime < started - 3):
        raise ValueError("不是本次完整下载")
    body = tabular.to_csv_text(raw, path.name)
    begin, end, rows = audit.parse_bill(body)
    # Web-Agent filenames use the requested 30 days. The website offers a
    # calendar month, whose actual start can differ. Use the official header.
    if (end.date() not in (last, last + timedelta(days=1))
            or abs((begin.date() - first).days) > 3 or not rows
            or end.replace(tzinfo=ZONE).timestamp() < started - 120):
        raise ValueError("未确认当次账单区间")
    return path, raw, body, begin, end, rows


def prepare(db, *, meta, started, job):
    path, raw, body, begin, end, rows = _download(meta, started)
    digest = sha256(raw).hexdigest()
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(20261021, 42)"))
    _confirm_owner(db, body)
    prior = ingest._hash_exists(db, digest)
    report = alipay_import.import_alipay_csv(db, body, account=audit.ACCOUNT, commit=False)
    if (report.errors or report.skipped_invalid or not report.reconciliation_ok
            or report.inserted + report.skipped_duplicate != len(rows)
            or sum(x["source_count"] for x in report.daily_reconciliation) != len(rows)):
        raise ValueError("主力号流水逐日核对未通过")
    done = datetime.now(ZONE).replace(tzinfo=None).isoformat(timespec="seconds")
    if prior is not None and (prior.row_summary or {}).get("agent_status") == "imported":
        if prior.kind != "alipay" or prior.row_summary.get("account") != audit.ACCOUNT or report.inserted:
            raise ValueError("归档与主力号流水不一致")
        archive = prior
    else:
        summary = dict(ingest._report_to_dict(report), account=audit.ACCOUNT,
                       agent_status="imported", scan_job=job)
        archive = import_storage.archive(db, content=raw, original_name=path.name,
            kind="alipay", source="api", row_summary=summary).file
    if sha256(import_storage.read(archive.stored_path)).hexdigest() != digest:
        raise ValueError("归档核对未通过")
    result = dict(status="done", job=job, at=done, file_id=archive.id, sha256=digest,
                  date_from=begin.date().isoformat(), date_to=end.date().isoformat(),
                  inserted=report.inserted, skipped_duplicate=report.skipped_duplicate,
                  days=len(report.daily_reconciliation))
    keys = (ingest.KEY_STATE, ingest.KEY_SCAN_RESULTS, ingest.KEY_PENDING_SCAN)
    db.execute(select(SystemSetting.key).where(SystemSetting.key.in_(keys))
               .order_by(SystemSetting.key).with_for_update()).all()
    state = ingest._load_json(db, ingest.KEY_STATE)
    state[ingest.STATE_MAIN_ALIPAY_FLOW] = done
    task = ingest.MAIN_ALIPAY_FLOW_TASK
    state.setdefault(ingest.STATE_FINANCE_TASK_SUCCESS, {})[task] = done
    ingest._save_json(db, ingest.KEY_STATE, state)
    results = ingest.get_scan_results(db)
    results[task] = result
    ingest._save_json(db, ingest.KEY_SCAN_RESULTS, results)
    remaining = [x for x in ingest.get_pending_scans(db) if x != task]
    ingest._save_json(db, ingest.KEY_PENDING_SCAN, remaining)
    ingest._save_json(db, "alipay_main_daily_reconciliation",
                      dict(checked_at=done, ok=True, days=report.daily_reconciliation))
    notices.resolve(db, notices.ALIPAY_LOGIN)
    return result
