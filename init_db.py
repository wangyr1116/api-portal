"""本地初始化数据库：python init_db.py"""

from app.db import init_db


if __name__ == "__main__":
    init_db()
    print("数据库和 M1/M1.5 表结构已就绪。")
