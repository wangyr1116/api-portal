"""持久化渠道终态通知。网络请求在领取事务提交后执行。"""
import hashlib
import hmac
import http.client
import json
import logging
import threading
import urllib.request
from contextlib import closing

from .db import connect

MAX_ATTEMPTS = 8


def enqueue_terminal(cursor, channel_id: str, refund_id: str, status: str):
    cursor.execute(
        """INSERT INTO m5_channel_outbox(event_id, channel_refund_id, refund_id, event_type, available_at)
           SELECT %s, channel_refund_id, %s, %s,
                  TIMESTAMPADD(MICROSECOND, webhook_delay_ms * 1000, NOW(6))
           FROM m5_channel_refunds WHERE channel_refund_id=%s""",
        (f"terminal-{channel_id}", refund_id, f"refund.{status}", channel_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("missing channel refund for terminal notification")


def claim(only=None):
    with closing(connect()) as db, db.cursor() as cursor:
        cursor.execute(
            """SELECT * FROM m5_channel_outbox
               WHERE status IN ('pending','sending') AND available_at <= NOW(6)
               AND (%s IS NULL OR refund_id=%s) ORDER BY available_at, event_id LIMIT 1 FOR UPDATE SKIP LOCKED""", (only,only)
        )
        row = cursor.fetchone()
        if not row:
            return None
        cursor.execute(
            "SELECT webhook_mode, fault_attempts FROM m5_channel_refunds WHERE channel_refund_id=%s",
            (row["channel_refund_id"],),
        )
        plan = cursor.fetchone()
        row["fault"] = plan["webhook_mode"] if row["attempts"] < plan["fault_attempts"] else "normal"
        # 过期租约可重新领取。attempts 兼作版本号，拒绝迟到的旧投递结果。
        cursor.execute(
            """UPDATE m5_channel_outbox SET status='sending', attempts=attempts+1,
               available_at=NOW(6)+INTERVAL 30 SECOND WHERE event_id=%s""",
            (row["event_id"],),
        )
        db.commit()
        row["attempts"] += 1
        return row


def deliver_one(url: str, secret: str, *, only=None) -> bool:
    row = claim(only)
    if not row:
        return False
    event = {k: row[k] for k in ("event_id", "refund_id", "channel_refund_id", "event_type")}
    event["event_seq"] = 1  # 每笔仅发送一次终态事件，所有重试沿用同一事件
    raw = json.dumps(event, sort_keys=True).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    request = urllib.request.Request(url, data=raw, headers={
        "Content-Type": "application/json", "X-M5-Signature": "sha256=" + signature,
    })
    error = None
    status = "sent"
    try:
        if row["fault"] == "fail":
            raise ConnectionError("sandbox: webhook unavailable")
        with urllib.request.urlopen(request, timeout=3) as response:
            if row["fault"] == "lost_ack" and response.status == 200:
                raise TimeoutError("sandbox: acknowledgement discarded")
            ack = json.load(response)
            if response.status != 200 or not isinstance(ack, dict) or ack.get("ok") is not True:
                raise ValueError("Invalid webhook acknowledgement")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        error = str(exc)[:255]
        status = "dead" if row["attempts"] >= MAX_ATTEMPTS else "pending"
    with closing(connect()) as db, db.cursor() as cursor:
        cursor.execute(
            """UPDATE m5_channel_outbox SET status=%s, last_error=%s,
               sent_at=IF(%s='sent', NOW(6), NULL), available_at=NOW(6)+INTERVAL %s SECOND
               WHERE event_id=%s AND status='sending' AND attempts=%s""",
            (status, error, status, 2 ** min(row["attempts"], 6), row["event_id"], row["attempts"]),
        )
        db.commit()
    return True


def dispatch(stop: threading.Event, url: str, secret: str):
    while not stop.is_set():
        try:
            if not deliver_one(url, secret):
                stop.wait(0.5)
        except Exception:
            logging.exception("Channel notification worker error")
            stop.wait(2)
