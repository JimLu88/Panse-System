"""One short-lived, authenticated SSH stdin stream per daily job. Never emit a key."""

import json
import sys

from app.database import SessionLocal
from app.services.customer_deepseek import ReviewError, complete, configured_key


def reply(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


def main():
    with SessionLocal() as db:
        if not configured_key(db):
            reply({"error": "deepseek_key_missing"})
            return
    reply({"ready": True})
    for raw in sys.stdin.buffer:
        try:
            if len(raw) > 500_000:
                raise ReviewError("review_too_large")
            request = json.loads(raw)
            with SessionLocal() as db:
                key = configured_key(db)
            result = complete(key, request["instruction"], request["input"])
            reply({"response": result})
        except ReviewError as exc:
            reply({"error": str(exc)})
            break
        except (KeyError, TypeError, ValueError):
            reply({"error": "bad_review_request"})
            break


if __name__ == "__main__":
    main()
