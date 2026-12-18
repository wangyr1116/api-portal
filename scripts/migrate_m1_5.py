"""应用 M1.5 退款沙箱迁移。

用法：
    .\\.venv\\Scripts\\python.exe scripts\\migrate_m1_5.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import apply_m1_5_migration, init_db  # noqa: E402


def main() -> int:
    # init_db 会确保数据库和 M1 表存在，随后幂等应用 M1.5 增量迁移。
    init_db()
    apply_m1_5_migration()
    print("M1.5 迁移完成：business_context、sandbox_orders、refund_requests 已就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
