"""Windows trigger for one ERP customer reminder. Never starts Edge or Qianniu."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import customer_daily as daily
from customer_archive import SH, SSH, read, shift
from customer_followup_packet import encode, require

ROOT = daily.STATE / "群提醒"
SERVER = Path(__file__).with_name("customer_morning_erp.py")


def proof(day):
    # No fresh browser query on this path. Missing roster and unfinished review are holds.
    folder = daily.receipt.root / daily.key(day)
    history = folder / "history.json"
    review = folder / "deepseek-review.json"
    if not history.is_file():
        record = daily.STATE / (day + ".json")
        if record.exists():
            run = read(record)
            if (run.get("day") == run.get("source_day") == day
                    and run.get("staff") == shift(day)
                    and run.get("stage") in {"login_required", "verification_required",
                                            "roster_missing", "failed"}):
                return {"state": run["stage"]}
        return {"state": "waiting_roster"}
    if not review.is_file():
        return {"state": "waiting_review"}
    audit = read(review)
    if audit["checks"]["issues"]:
        return {"state": "needs_review"}
    raw = history.read_bytes()
    require(audit["digest"] == sha256(raw).hexdigest(), "changed_history")
    data = json.loads(raw)
    require(data["day"] == day and data["staff"] == shift(day), "wrong_shift")
    inventory = read(folder / "inventory.json")
    require(inventory["screens"] > 0 and all(
        (folder / f"名单{i}.jpg").stat().st_size > 0
        for i in range(1, inventory["screens"] + 1)), "missing_screenshot")
    archive = daily.archive.Archive()
    daily.archive.daily(archive, data, inventory)
    archive.finalize()
    checked = [(x["row"], x["through"]) for x in audit["checks"]["checks"]]
    require(checked == [(i, len(lines)) for i, lines in enumerate(data["archive"], 1)],
            "incomplete_review")
    packet = encode(inventory, audit["outcome"], data)
    body = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return dict(day=day, digest=sha256(body).hexdigest(), customers=len(archive.names),
                messages=len(archive.rows),
                archive=sha256("".join(x["digest"] for x in archive.rows).encode()).hexdigest())


def call_erp(payload, *, check_only):
    # Ship fixed code separately from the counts/hashes. No customer content or keys.
    cmd = "sudo -n /usr/local/bin/docker exec -i panse-system-api-1 python -B -c "
    proc = subprocess.run(SSH + [cmd + shlex.quote(SERVER.read_text(encoding="utf8"))],
                          input=json.dumps(dict(payload, check_only=check_only)).encode(),
                          capture_output=True, timeout=100,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(proc.returncode == 0, "erp_check_failed")
    return json.loads(proc.stdout.splitlines()[-1])


def tick(now, *, check_only):
    now = now.astimezone(SH)
    if not check_only and not 10 <= now.hour < 21:
        return {"state": "quiet"}
    day = str(now.date() - timedelta(days=1))
    receipt = ROOT / (str(now.date()) + ".json")
    if not check_only and receipt.exists():
        previous = read(receipt)
        if previous.get("day") == day and previous["state"] in (
            "verified", "updated", "unchanged", "uncertain",
        ):
            return previous
    try:
        payload = proof(day)
        result = payload if "state" in payload else call_erp(payload, check_only=check_only)
    except Exception as exc:
        result = {"state": "check_failed", "error": type(exc).__name__}
    result.update(day=day, checked_at=now.isoformat(timespec="seconds"))
    if not check_only:
        daily.persist(receipt, result)
    return result


def main():
    import msvcrt
    if sys.argv[1:] not in (["--scheduled"], ["--check"]):
        return 2
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "timer.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 3
        result = tick(datetime.now(SH), check_only=sys.argv[1] == "--check")
        if sys.stdout:
            print(json.dumps(result))
        return int(result["state"] in {"check_failed", "uncertain", "failed"})


if __name__ == "__main__":
    sys.exit(main())
