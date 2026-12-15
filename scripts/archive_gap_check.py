"""Read-only, bounded check for specific missing days in existing ERP archive.
Use customer_archive.py --daily ... --publish for actual ingestion. Never push old tasks.
"""

import json
from datetime import date, timedelta
from hashlib import md5
from pathlib import Path

from customer_archive import collect, run_sql, shift

ROOT = Path("D:/AI/智能客服/本地数据/客服待办预览")
DAYS = tuple(str(date(2026, 11, 23) + timedelta(days=i)) for i in range(8)) + tuple(
    f"2026-12-{i:02d}" for i in [3, 5, 6, 7, 8, 9, 10, 11, 12, 13]
)


def state():
    cmd = """BEGIN READ ONLY;
SELECT json_build_array(source,count(*),md5(string_agg(digest,'' ORDER BY seq)))
FROM chat_messages WHERE source ~ '^2026-(11|12)-' GROUP BY source;
ROLLBACK;"""
    return {s: (n, h) for s, n, h in map(json.loads, run_sql([cmd]).splitlines())}


def next_days(remote):
    pending = []
    done = []
    for day in DAYS:
        staff = shift(day)
        src = day + " · " + staff
        folder = ROOT / (day + "-" + staff)
        count = 0
        if (folder / "history.json").exists():
            a = collect(folder)
            a.finalize()
            count = len(a.rows)
            if any(r["source"] != src for r in a.rows):
                raise ValueError("wrong day or staff")
            if count == 0:
                raise ValueError("empty day needs separate evidence")
            if src in remote:
                n, h = remote[src]
                if (
                    not 0 < n <= count
                    or md5(
                        "".join(r["digest"] for r in a.rows[:n]).encode()
                    ).hexdigest()
                    != h
                ):
                    raise ValueError("archive signature conflict " + day)
                if n == count:
                    done.append(day)
                    continue
        elif src in remote or folder.exists():
            raise ValueError("private file needs review " + day)
        pending.append(
            {
                "day": day,
                "staff": staff,
                "action": "resume_private_file" if count else "query_history",
            }
        )
    return {
        "verified_dates": done,
        "remaining": len(pending),
        "next_dates": pending[:3],
        "stop": not pending,
    }


if __name__ == "__main__":
    print(json.dumps(next_days(state()), ensure_ascii=False))
