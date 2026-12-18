"""重置退款沙箱演示数据。

默认只清空退款表并重建固定订单，保留 M1 工单和失败证据：
    .\\.venv\\Scripts\\python.exe scripts\\reset_demo_data.py

同时清空工单/失败证据（谨慎，仅本地演示或测试库）：
    .\\.venv\\Scripts\\python.exe scripts\\reset_demo_data.py --all

指定测试库：
    $env:DB_NAME="api_portal_test"
    .\\.venv\\Scripts\\python.exe scripts\\reset_demo_data.py --all
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import DB_NAME  # noqa: E402
from app.db import init_db  # noqa: E402
from app.seed import reset_all_data, reset_refund_data  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all",
        action="store_true",
        help="同时清空 tickets 和 request_failures；仅用于本地/测试库。",
    )
    args = parser.parse_args()

    if DB_NAME == "api_portal" and args.all:
        print("当前 DB_NAME=api_portal。--all 会删除 M1 演示工单和失败证据。")
        answer = input("确认继续请输入 YES: ").strip()
        if answer != "YES":
            print("已取消。")
            return 1

    init_db()
    if args.all:
        reset_all_data()
        print(f"数据库 {DB_NAME} 已清空退款、工单和失败证据，并重建固定订单。")
    else:
        reset_refund_data()
        print(f"数据库 {DB_NAME} 的退款数据已重置，并重建固定订单；M1 工单保留。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
