"""M5 任务 worker 入口。

用法：
  python scripts/run_m5_worker.py --once
  python scripts/run_m5_worker.py --max-jobs 50
  python scripts/run_m5_worker.py --loop --poll-interval 2

生产中可启动多个进程；MySQL FOR UPDATE SKIP LOCKED 与租约机制负责并发领取和故障接管。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_NAME", "api_portal_m5")
os.environ.setdefault("DB_PORT", "3307")

from app import m5_async_refunds as payments  # noqa: E402
from app import m5_jobs as jobs  # noqa: E402
from app.db import init_db  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Run M5 transactional job worker")
    parser.add_argument("--once", action="store_true", help="只处理当前可领取的一批任务后退出")
    parser.add_argument("--loop", action="store_true", help="持续轮询")
    parser.add_argument("--max-jobs", type=int, default=50)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--worker-id", default=f"worker-{os.getpid()}")
    parser.add_argument("--skip-init", action="store_true", help="Schema already prepared by Compose init")
    args = parser.parse_args()

    if not args.skip_init:
        init_db()
        payments.init_m5_schema()
        jobs.init_job_schema()

    if args.loop:
        print(f"{args.worker_id} started; poll_interval={args.poll_interval}s", flush=True)
        while True:
            result = jobs.run_worker(max_jobs=args.max_jobs, worker_id=args.worker_id)
            if result["processed_count"]:
                print(result, flush=True)
            time.sleep(args.poll_interval)

    result = jobs.run_worker(max_jobs=args.max_jobs, worker_id=args.worker_id)
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
