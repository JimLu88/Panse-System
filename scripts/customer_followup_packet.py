"""Prepare one closed Shanghai day from a private roster and reviewed outcomes.

Only publish redacted service tasks, never the customer list, chat logs or images.
Usage: python scripts/customer_followup_packet.py <private-day-folder> [--publish]
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

INBOX = Path(r"\\192.168.31.21\docker\panse\agent_output\customer-followup")
FIELDS = {"scenario", "row", "topic", "at", "action", "evidence", "summary", "order_no", "due", "progress", "source_line", "reviewed_through"}


CN = timezone(timedelta(hours=8))


def last_shift_day(now=None):
    """Lock the latest finished shift at 23:30 Shanghai time, even for a midnight catch-up."""
    local = now.astimezone(CN) if now is not None else datetime.now(CN)
    return (local - timedelta(hours=23, minutes=30)).date()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def pending_index(roster):
    """Private review input only. No raw chats, customer list or order changes."""
    from customer_archive import run_sql
    rows = {hashlib.sha256(("431991266|" + x["name"].strip()).encode()).hexdigest():i
            for i,x in enumerate(roster["rows"],1)}
    if not rows:
        return []
    day = date.fromisoformat(roster["day"])
    ids = ",".join("'" + p + "'" for p in rows)
    result = run_sql(["SELECT json_build_array(fact->>'peer',fact->>'topic',fact->>'order_no',"
                      "fact->>'action',fact->>'summary',state) FROM customer_followups "
                      f"WHERE day < '{day}' AND state IN ('open','waiting') AND fact->>'peer' IN (" + ids + ");"])
    return [dict(row=rows[p], topic=t, order_no=n, action=a, summary=s, state=st)
            for p,t,n,a,s,st in map(json.loads,result.splitlines())]


def encode(roster, outcomes, history):
    now = datetime.now(CN)
    day = date.fromisoformat(roster["day"])
    require(day <= last_shift_day(now) and (now.date()-day).days <= 7, "only closed days in the last week")
    employee = roster["staff"]
    require(re.fullmatch(r"[\w-]{1,32}", employee), "invalid employee")
    require(employee == ("tb697331180593" if day.weekday() == 5 else "鹭鸶"), "wrong service shift")
    people = roster["rows"]
    names = [r["name"].strip() for r in people]
    require(len(set(names)) == len(names) <= 5000 and all(names), "ambiguous roster")
    require((people or roster.get("confirmed_empty") is True) and all(
            r["end"] is True and all(type(r[k]) is int and r[k] >= 0 for k in ("unknown", "image", "total"))
            and 0 < r["total"] and r["unknown"] + r["image"] <= r["total"] for r in people),
            "incomplete history")
    require(outcomes["staff"] == employee and outcomes["day"] == str(day)
            and outcomes["shop"] == "畔色木作" and outcomes["reviewed"] == len(names), "wrong coverage")
    require(len(outcomes["events"]) <= 500, "too many items")
    require(all(history.get(k)==roster.get(k) for k in ("staff","day","rows"))
            and len(history["archive"])==len(people), "history mismatch")
    for person, messages in zip(people, history["archive"]):
        require(len(messages) == person["total"] and all(m["date"] == str(day) for m in messages),
                "mixed days or missing messages")
    result = []
    for item in outcomes["events"]:
        require(not (set(item) - FIELDS), "unapproved data")
        row = item["row"]
        require(type(row) is int and 1 <= row <= len(names), "wrong row")
        name = names[row-1]
        peer = hashlib.sha256(("431991266|" + name).encode()).hexdigest()
        prefix = re.sub(r"[^\w-]", "", name)[:2] or "客"
        summary = item["summary"]
        require(not any(n in summary for n in names if len(n) >= 3), "nickname in summary")
        require(not re.search(r"https?://|@|\d{7,}|(?:电话|地址|收件人|密码|口令)\s*[:：]|[\r\n]", summary),
                "private data in summary")
        require(item["action"] in {"notify","quote","drawing","reply","aftercare","replacement","pickup","delivery",
                "install","refund","spec","hold","change"} and item["evidence"] in
                {"inquiry","answered","promise","request","unfinished","risk","resolved"}, "unknown action")
        require(re.fullmatch(r"[a-z0-9_-]{1,48}", item["topic"]) and
                re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", item["at"]), "invalid topic or time")
        require(4<=len(summary)<=240 and (not item.get("order_no") or
                re.fullmatch("[0-9]{12,24}", item["order_no"])), "invalid evidence")
        if item.get("due"):
            date.fromisoformat(item["due"])
        if item["evidence"] in {"inquiry","risk","unfinished"}:
            continue
        progress = item.get("progress")
        require(progress in {"pending","conditional","completed","withdrawn","waiting_customer"}, "missing review")
        require((item["evidence"] in {"resolved","answered"}) == (progress in {"completed","withdrawn"}), "inconsistent resolution")
        lines=history["archive"][row-1]
        idx=item.get("source_line")
        require(type(idx) is int and 1 <= idx <= len(lines) == item.get("reviewed_through") == people[row-1]["total"],
                "review to the last message required")
        msg=lines[idx-1]
        require(msg["date"]==str(day) and msg["at"][:5]==item["at"], "source date or time mismatch")
        if progress in {"pending","conditional"}:
            author=msg["author"]
            shop=author=="tb697331180593" or author.startswith("tb697331180593:")
            require(shop if item["evidence"]=="promise" else author==name, "wrong speaker")
            require(msg["text"].strip().rstrip("。！!~～") not in {"","好的","嗯嗯","收到","谢谢","好","嗯呢"}
                    and "请在客户端查看" not in msg["text"], "no explicit action")
        scenario = item.get("scenario")
        if item["action"] == "install":
            require(scenario in {"standard_install","return_visit","special_install"}, "check installation type")
            if scenario == "standard_install" and progress in {"pending","conditional"}:
                continue
            if scenario == "return_visit" and progress == "conditional":
                item = dict(item, progress="pending")
        elif item["action"] == "notify":
            require(scenario in {"notice_present","notice_missing"}, "verify shipping note first")
            if scenario == "notice_present" and progress in {"pending","conditional"}:
                continue
            if progress == "conditional":
                item = dict(item, progress="pending")
        else:
            require(scenario in {None,"other"}, "inconsistent review type")
            if item["action"] == "delivery" and re.search("发货前.{0,8}(通知|联系)|通知延迟发货", summary):
                raise ValueError("verify shipping note first")
        if item["action"]=="spec" and not item.get("order_no"):
            continue
        result.append(dict({k:v for k,v in item.items() if k not in {"row","source_line","reviewed_through"}},
                           alias=prefix+"**"+peer[:4],peer=peer))
    return dict(schema_version=1,shop="畔色木作",employee=employee,day=str(day),
                conversations=len(names),inspected=len(names),messages=sum(x["total"] for x in people),
                hidden=sum(x["unknown"] for x in people),images=sum(x["image"] for x in people),events=result)


def publish(packet, folder):
    folder.mkdir(parents=True,exist_ok=True)
    file=folder/(packet["day"]+"-"+packet["employee"]+".json")
    data=json.dumps(packet,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()
    if file.exists():
        require(file.read_bytes()==data, "daily file already exists with different content")
        return "unchanged"
    with tempfile.NamedTemporaryFile(dir=folder,delete=False,suffix=".pending") as temp:
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
    staged=Path(temp.name)
    try:
        if os.name=="nt":
            staged.rename(file)  # Windows refuses replacement, including on SMB.
        else:
            os.link(staged,file)
        require(file.read_bytes()==data,"readback failed")
    finally:
        staged.unlink(missing_ok=True)
    return "saved"


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--publish",action="store_true",help="Send only the masked packet to the ERP inbox")
    parser.add_argument("--pending",action="store_true",help="List previous open topics locally for today's roster")
    args=parser.parse_args()
    def load(name):
        return json.loads((args.folder/name).read_text(encoding="utf-8-sig"))
    roster=load("inventory.json")
    if args.pending:
        require(not args.publish,"read-only index")
        index=pending_index(roster)
        (args.folder/"pending.private.json").write_text(json.dumps(index,ensure_ascii=False),encoding="utf8")
        print(json.dumps(dict(previous=len(index))))
        raise SystemExit
    packet=encode(roster,load("outcomes.json"),load("history.json"))
    local=publish(packet,args.folder/"redacted")
    remote=publish(packet,INBOX) if args.publish else "not_requested"
    print(json.dumps(dict(day=packet["day"],inspected=packet["inspected"],events=len(packet["events"]),
                          local=local,erp=remote)))
