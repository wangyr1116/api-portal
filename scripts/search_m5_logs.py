"""按关联 ID 检索 M5 JSON Lines 日志。

示例：
  python scripts/search_m5_logs.py --request-id m5-obs-20261220151643
  python scripts/search_m5_logs.py --refund-id M5R... --log-file data/m5_observability_smoke.jsonl
  python scripts/search_m5_logs.py --job-id M5JOB... --level WARNING
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log-file", default="data/m5_observability_smoke.jsonl")
    parser.add_argument("--request-id")
    parser.add_argument("--refund-id")
    parser.add_argument("--job-id")
    parser.add_argument("--ticket-id")
    parser.add_argument("--level")
    args = parser.parse_args()

    path = Path(args.log_file)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        print(f"log file not found: {path}", file=sys.stderr)
        return 2

    filters = {
        "request_id": args.request_id,
        "refund_id": args.refund_id,
        "job_id": args.job_id,
        "ticket_id": args.ticket_id,
        "level": args.level.upper() if args.level else None,
    }
    matched = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if all(value is None or row.get(key) == value for key, value in filters.items()):
            print(json.dumps(row, ensure_ascii=False))
            matched += 1

    print(f"matched={matched}", file=sys.stderr)
    return 0 if matched else 1


if __name__ == "__main__":
    raise SystemExit(main())
