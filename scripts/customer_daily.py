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
import customer_card_preview as preview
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


def collect_day(day, status, *, assist=False):
    folder = receipt.root / key(day)
    if not (folder / "history.json").exists():
        status("query", source_day=day)
        with web.browser(interactive=assist) as pg:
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


def preview_path(day):
    return STATE / "客服预览" / (date.fromisoformat(day).isoformat() + ".html")


def stage_report(day, folder, status, envelope, issues):
    path = preview_path(day)
    if path.with_suffix(".requested").is_file() or issues:
        status("preview", unverified=issues)
        preview.save(path, day, card=preview.project(envelope), issues=issues,
                     coverage=(envelope["inspected"], envelope["messages"]))
    if issues:
        # The ERP inbox is immutable. Keep the chat archive and draft for review.
        status("needs_review", unverified=issues)
        return False
    packet.publish(envelope, folder / "redacted")
    status("submit", events=len(envelope["events"]), unverified=[])
    packet.publish(envelope, packet.INBOX)
    return True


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
    return stage_report(day, folder, status, envelope, review["checks"]["issues"])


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


def run(day, status, *, assist=False):
    current = received(day)
    if current:
        packet.require(
            (receipt.root / key(day) / "history.json").exists(),
            "existing_day_missing_private_source",
        )
    folder, a = collect_day(day, status, assist=True) if assist else collect_day(day, status)
    if not current:
        publish_archive(a)
        status("archived", customers=len(a.names), messages=len(a.rows))
        if not (packet.INBOX / (key(day) + ".json")).exists():
            if not submit(day, folder, status):
                return 2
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
        if not assist:
            recover_gaps(folder, status)
    status("complete")
    return 0


def scheduled_attempt(previous, day, now):
    """Only retry an explicit empty roster once. No second request after a challenge."""
    if not previous:
        return 1
    if (previous.get("stage") == "roster_pending"
            and previous.get("day") == previous.get("source_day") == day
            and previous.get("staff") == archive.shift(day)
            and previous.get("attempt") == 1
            and now.date() > date.fromisoformat(day)
            and (now.hour, now.minute) >= (8, 30)):
        return 2
    return 0


def main():
    import msvcrt

    if sys.argv[1:] not in ([], ["--scheduled"], ["--assist"]):
        return 2
    assist = sys.argv[1:] == ["--assist"]
    STATE.mkdir(parents=True, exist_ok=True)
    now = datetime.now(SH)
    day = str(packet.last_shift_day(now))
    with (STATE / "runner.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 3
        dest = STATE / (day + ".json")
        attempt = 1
        if assist:
            previous = archive.read(dest) if dest.exists() else {}
            if (previous.get("stage") not in {"verification_required", "login_required"}
                    or previous.get("day") != day or previous.get("source_day") != day
                    or previous.get("staff") != archive.shift(day)):
                return 2
            attempt = int(previous.get("attempt", 1)) + 1
        if "--scheduled" in sys.argv:
            attempt = scheduled_attempt(archive.read(dest) if dest.exists() else None, day, now)
            if not attempt:
                return 0
        record = {
            "mode": "assisted" if assist else "background",
            "attempt": attempt,
            "day": day,
            "staff": archive.shift(day),
            "version": Path(__file__).resolve().parents[1].name,
        }

        def status(stage, **values):
            record.update(
                values,
                stage=stage,
                updated=datetime.now(SH).isoformat(timespec="seconds"),
            )
            record["提示"] = {
                "login_required": "淘宝要求登录，后台已停，未打开桌面窗口。",
                "verification_required": "淘宝要求人工验证，后台已停，不自动重试。",
                "roster_pending": "淘宝尚未返回名单，次日 08:30 补查一次。",
                "roster_missing": "名单仍为空，未生成日报。",
                "needs_review": "有事项需要核实，请按 unverified 中的名单序号核对原单。",
                "complete": "当班聊天档案和日报已核对。",
                "failed": "本次未完成，请核对失败阶段。不要将缺报当作零待办。",
                "waiting_for_key": "聊天已归档，请到系统设置的客服待办填写 DeepSeek 密钥。",
                "waiting_erp": "已交付文件，等待 ERP 接收。",
            }.get(stage, "正在处理")
            persist(dest, record)
            persist(STATE / "latest.json", record)
            path = preview_path(day)
            if (path.with_suffix(".requested").is_file() and record.get("source_day", day) == day
                    and stage in {"login_required", "verification_required", "roster_pending",
                                  "roster_missing", "waiting_for_key", "failed"}):
                preview.save(path, day, note=record["提示"])

        try:
            status("started")
            return run(day, status, assist=assist)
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
            if code in ("login_required", "verification_required"):
                status(code, reason=code, during=record["stage"])
                return 5
            if code == "roster_pending" and record.get("source_day") == day:
                status("roster_pending" if attempt == 1 and
                       (now.date() == date.fromisoformat(day) or (now.hour, now.minute) < (8, 30))
                       else "roster_missing", reason=code)
                return 6
            status("failed", reason=code, during=record["stage"])
            return 1


if __name__ == "__main__":
    sys.exit(main())
