"""Run/resume a dedicated local shadow ledger, never an old production ledger.

Example: python -m app.cli.unified_finance run --database D:/.../shadow.sqlite
  --snapshot D:/.../01-current-data.json --supplements D:/.../02-supplements.json
  --as-of 2026-12-02 --year 2026 --run-key review-20261203

The CLI defaults to local preview. External adapter execution is deliberately
injected by the authorized application/scheduler entry point, not auto-enabled
from an old chat or from availability of account credentials.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.models.unified_finance import (
    UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceNote, UnifiedFinanceRow,
)
from app.services.unified_finance_pipeline import run_shadow, run_status
from app.services.unified_finance_source import build_snapshot


SHADOW_TABLES = [model.__table__ for model in
                 (UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceNote, UnifiedFinanceRow)]


def open_shadow_database(path: str):
    target = Path(path).resolve()
    if target.suffix.lower() not in (".sqlite", ".sqlite3", ".db"):
        raise ValueError("dedicated_shadow_database_path_required")
    target.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine("sqlite:///" + target.as_posix(), future=True)
    existing = set(inspect(engine).get_table_names())
    if existing - {table.name for table in SHADOW_TABLES}:
        engine.dispose()
        raise ValueError("refusing_non_shadow_database")
    for table in SHADOW_TABLES:
        table.create(engine, checkfirst=True)
    return engine, target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="统一财务影子试算/断点查询（不修改业务旧账）")
    parser.add_argument("command", choices=("run", "resume", "status"))
    parser.add_argument("--database", required=True, help="独立本地影子 SQLite 文件")
    parser.add_argument("--run-key", required=True)
    parser.add_argument("--snapshot")
    parser.add_argument("--supplements")
    parser.add_argument("--as-of")
    parser.add_argument("--year", type=int, default=2026)
    args = parser.parse_args(argv)
    if args.command != "status" and (not args.snapshot or not args.as_of):
        parser.error("run/resume require --snapshot and --as-of")
    engine, target = open_shadow_database(args.database)
    try:
        with Session(engine) as db:
            if args.command == "status":
                receipt = run_status(db, args.run_key)
                if receipt is None:
                    print(json.dumps({"state": "not_found", "run_key": args.run_key}, ensure_ascii=False))
                    return 2
            else:
                capture = lambda: build_snapshot(snapshot_path=args.snapshot, supplements_path=args.supplements,
                                                 as_of=args.as_of, year=args.year)
                receipt = run_shadow(db, capture=capture, run_key=args.run_key,
                                     resume=args.command == "resume", lock_path=target.with_suffix(".lock"))
            print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
            return 0 if receipt.get("complete") else 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
