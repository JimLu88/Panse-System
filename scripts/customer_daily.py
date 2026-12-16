"""Local daily job. Latest closed Beijing shift. No order changes, reception or Feishu."""

import json
import re
import sys
import time
from datetime import date, datetime
from hashlib import md5, sha256
from pathlib import Path

import archive_gap_check as gaps
import customer_archive as archive
import customer_archive_receive as receipt
import customer_deepseek_review as review_ai
import customer_followup_packet as packet
import customer_web_history as web

STATE = Path("D:/AI/畔色ERP系统/客服待办/运行记录")
SH = archive.SH


def persist(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    temp = path.with_suffix(".pending")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf8")
    temp.replace(path)


def key(day):
    return date.fromisoformat(day).isoformat() + "-" + archive.shift(day)


def received(day):
    result = archive.run_sql(
        [
            (
                "SELECT json_build_array(digest,coverage->>'inspected',coverage->>'messages') "
                f"FROM customer_followup_days WHERE key='{key(day)}';"
            )
        ]
    )
    return json.loads(result) if result else None


def verify_daily(day, a, folder, remote):
    path = packet.INBOX / (key(day) + ".json")
    packet.require(
        path.is_file() and sha256(path.read_bytes()).hexdigest() == remote[0],
        "daily_hash_mismatch",
    )
    packet.require(
        [len(a.names), len(a.rows)] == list(map(int, remote[1:])), "incorrect_coverage"
    )
    source = day + " · " + archive.shift(day)
    result = archive.run_sql(
        [
            f"SELECT json_build_array(count(*),md5(string_agg(digest,'' ORDER BY seq))) FROM chat_messages WHERE source='{source}';"
        ]
    )
    packet.require(
        json.loads(result)
        == [
            len(a.rows),
            md5("".join(x["digest"] for x in a.rows).encode()).hexdigest(),
        ],
        "archive_mismatch",
    )
    return {"customers": len(a.names), "messages": len(a.rows), "erp_verified": True}


def collect_day(day, status):
    folder = receipt.root / key(day)
    if not (folder / "history.json").exists():
        status("query", source_day=day)
        with web.browser() as pg:
            pg.customer_status = status
            data = web.capture(pg, day, receipt.root / ".partial" / key(day))
            receipt.save(data)
    inv = archive.read(folder / "inventory.json")
    packet.require(
        inv["day"] == day
        and inv["staff"] == archive.shift(day)
        and inv["screens"] >= 1
        and all(
            (folder / f"名单{i}.jpg").stat().st_size > 0
            for i in range(1, inv["screens"] + 1)
        ),
        "missing_screenshot",
    )
    a = archive.collect(folder)
    a.finalize()
    packet.require(a.rows and len(a.names) == len(inv["rows"]), "invalid_archive")
    return folder, a


def publish_archive(a):
    result = archive.publish(a)
    packet.require(result["verified"] == len(a.rows), "incomplete_archive")


def submit(day, folder, status):
    history = archive.read(folder / "history.json")
    audit = folder / "deepseek-review.json"
    if not audit.exists():
        status("review")
        prior = packet.pending_index(history)
        notes = review_ai.lookup(history)
        with review_ai.engine() as ask:
            output, checks = review_ai.review(ask, history, prior, notes)
        persist(
            audit,
            {
                "outcome": output,
                "checks": checks,
                "digest": sha256((folder / "history.json").read_bytes()).hexdigest(),
            },
        )
    review = archive.read(audit)
    packet.require(
        review["digest"] == sha256((folder / "history.json").read_bytes()).hexdigest(),
        "changed_history",
    )
    envelope = packet.encode(
        archive.read(folder / "inventory.json"), review["outcome"], history
    )
    packet.publish(envelope, folder / "redacted")
    status(
        "submit", events=len(envelope["events"]), unverified=review["checks"]["issues"]
    )
    packet.publish(envelope, packet.INBOX)


def recover_gaps(folder, status):
    # One fixed selection per report. A restart can resume it, never add another group.
    choice = folder / "gap-batch.json"
    if not choice.exists():
        persist(choice, gaps.next_days(gaps.state()))
    days = [x["day"] for x in archive.read(choice)["next_dates"]]
    packet.require(len(days) <= 3 and set(days) <= set(gaps.DAYS), "wrong_gap_dates")
    for day in days:
        if day in gaps.next_days(gaps.state())["verified_dates"]:
            continue
        _, a = collect_day(day, status)
        publish_archive(a)
        packet.require(
            day in gaps.next_days(gaps.state())["verified_dates"], "missing_gap"
        )
    status("archive_checked", historical=len(days))


def run(day, status):
    current = received(day)
    if current:
        packet.require(
            (receipt.root / key(day) / "history.json").exists(),
            "existing_day_missing_private_source",
        )
    folder, a = collect_day(day, status)
    if not current:
        publish_archive(a)
        status("archived", customers=len(a.names), messages=len(a.rows))
        if not (packet.INBOX / (key(day) + ".json")).exists():
            submit(day, folder, status)
        status("waiting_erp")
        for _ in range(40):
            current = received(day)
            if current:
                break
            time.sleep(20)
        packet.require(current, "erp_receipt_pending")
    facts = verify_daily(day, a, folder, current)
    status("received", **facts)
    if (folder / "deepseek-review.json").exists():
        audit = archive.read(folder / "deepseek-review.json")
        issues = audit["checks"]["issues"]
        status("checked", unverified=issues)
        if issues:
            status("needs_review")
            return 2
        recover_gaps(folder, status)
    status("complete")
    return 0


def main():
    import msvcrt

    STATE.mkdir(parents=True, exist_ok=True)
    day = str(packet.last_shift_day())
    with (STATE / "runner.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 3
        record = {
            "day": day,
            "staff": archive.shift(day),
            "version": Path(__file__).resolve().parents[1].name,
        }
        dest = STATE / (day + ".json")

        def status(stage, **values):
            record.update(
                values,
                stage=stage,
                updated=datetime.now(SH).isoformat(timespec="seconds"),
            )
            record["提示"] = {
                "login_required": "请在专用 Edge 登录淘宝，登录后保留原页面。",
                "verification_required": "请在历史查询页手动验证，保留页面即可。",
                "needs_review": "有事项需要核实，请按 unverified 中的名单序号核对原单。",
                "complete": "当班聊天档案和日报已核对。",
                "failed": "本次未完成，请核对失败阶段。不要将缺报当作零待办。",
                "waiting_for_key": "聊天已归档，请到系统设置的客服待办填写 DeepSeek 密钥。",
                "waiting_erp": "已交付文件，等待 ERP 接收。",
            }.get(stage, "正在处理")
            persist(dest, record)
            persist(STATE / "latest.json", record)

        try:
            status("started")
            return run(day, status)
        except Exception as exc:  # noqa: BLE001 - never write customer data in task errors
            code = (
                str(exc)
                if isinstance(exc, ValueError)
                and re.fullmatch("[a-z_]{3,55}", str(exc))
                else type(exc).__name__
            )
            if code == "deepseek_key_missing":
                status("waiting_for_key", reason=code, erp_archive_verified=True)
                return 4
            status("failed", reason=code, during=record["stage"])
            return 1


if __name__ == "__main__":
    sys.exit(main())
