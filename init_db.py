"""本地初始化数据库：python init_db.py"""

from app.db import init_db
from app.m5_async_refunds import init_m5_schema
from app.m5_jobs import init_job_schema


if __name__ == "__main__":
    init_db()
    init_m5_schema()
    init_job_schema()
    print("数据库和 M1–M5 表结构已就绪。")
