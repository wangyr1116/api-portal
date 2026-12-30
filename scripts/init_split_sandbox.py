"""Bootstrap the two schemas in a dedicated local Compose sandbox."""
import os
import subprocess
import sys
from contextlib import closing

from app.db import connect, init_db
from app.config import DB_NAME
from app.m5_async_refunds import init_m5_schema


def bootstrap():
    if DB_NAME != "api_portal_m5":
        raise RuntimeError("Use only with the dedicated Compose sandbox")
    with closing(connect(use_database=False)) as db, db.cursor() as cur:
        cur.execute("""SELECT 1 FROM information_schema.tables
                       WHERE table_schema='api_portal_m5' AND table_name='m5_channel_refunds'""")
        if cur.fetchone():
            raise RuntimeError("Legacy shared schema detected. Use a fresh Compose project (-p refundsplit).")
        cur.execute("CREATE DATABASE IF NOT EXISTS payment_channel_m5 CHARACTER SET utf8mb4")
        for schema, user, key in [
            (DB_NAME, "merchant_app", "MERCHANT_APP_PASSWORD"),
            ("payment_channel_m5", "channel_app", "CHANNEL_APP_PASSWORD"),
        ]:
            cur.execute("CREATE USER IF NOT EXISTS %s@'%%' IDENTIFIED BY %s", (user, os.environ[key]))
            # Escape underscores in database-level grants (MySQL wildcard syntax).
            target = schema.replace("_", r"\_")
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{target}`.* TO %s@'%%'", (user,))
    init_db()
    init_m5_schema("merchant")
    # DB_NAME is bound at import time. Use a separate process for the channel migrations.
    subprocess.run([sys.executable, "-c", "from app.m5_async_refunds import init_m5_schema; init_m5_schema('channel')"],
                   env={**os.environ, "DB_NAME": "payment_channel_m5"}, check=True)


if __name__ == "__main__":
    bootstrap()
