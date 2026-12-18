"""应用 M2 AgentRun 与工单状态迁移。

用法：
    .\\.venv\\Scripts\\python.exe scripts\\migrate_m2.py

可重复执行；迁移会检查字段、约束和表是否已经存在。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import apply_m2_migration, init_db  # noqa: E402


def main() -> int:
    init_db()
    apply_m2_migration()
    print("M2 迁移完成：ticket_agent_runs 与工单状态机已就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
