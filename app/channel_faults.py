"""仅供本地沙箱使用的渠道故障计划。通过 CLI 管理，不提供 HTTP 管理路由。"""
import argparse
from contextlib import closing

from .db import connect


def configure(key: str, outcome="success", response="normal", delay_ms=0, ttl=600):
    if not 1 <= len(key) <= 100 or not 1 <= ttl <= 3600 or not 0 <= delay_ms <= 15000:
        raise ValueError("invalid key, ttl or delay")
    if outcome not in {"success", "failure", "hold", "reject"} or response not in {"normal", "504"}:
        raise ValueError("invalid fault plan")
    if outcome == "reject" and response != "normal":
        raise ValueError("immediate rejection already returns HTTP 422")
    with closing(connect()) as db, db.cursor() as cursor:
        cursor.execute("SELECT 1 FROM m5_channel_refunds WHERE idempotency_key=%s", (key,))
        if cursor.fetchone():
            raise ValueError("refund already accepted, use a fresh key")
        cursor.execute(
            """REPLACE INTO m5_channel_faults(idempotency_key,outcome,response_mode,delay_ms,expires_at)
               VALUES (%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND)""",
            (key, outcome, response, delay_ms, ttl),
        )
        db.commit()


def consume(cursor, key):
    cursor.execute(
        """SELECT outcome,response_mode,delay_ms,expires_at>NOW(6) AS active
           FROM m5_channel_faults WHERE idempotency_key=%s FOR UPDATE""", (key,),
    )
    plan = cursor.fetchone()
    if plan:
        cursor.execute("DELETE FROM m5_channel_faults WHERE idempotency_key=%s", (key,))
        if plan["active"]:
            return plan
    return {"outcome": "success", "response_mode": "normal", "delay_ms": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("key")
    parser.add_argument("--outcome", default="success", choices=["success", "failure", "hold", "reject"])
    parser.add_argument("--response", default="normal", choices=["normal", "504"])
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--ttl", type=int, default=600)
    parser.add_argument("--clear", action="store_true")
    args = parser.parse_args()
    if args.clear:
        with closing(connect()) as db, db.cursor() as cursor:
            cursor.execute("DELETE FROM m5_channel_faults WHERE idempotency_key=%s", (args.key,))
            db.commit()
    else:
        configure(args.key, args.outcome, args.response, args.delay_ms, args.ttl)
