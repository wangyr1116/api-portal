"""Bind support evidence to an existing local merchant report, never create a second ticket."""
from contextlib import closing

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from .db import connect
from .tickets import async_refund_evidence


class Selection(BaseModel):
    order: str
    revision: int = Field(ge=0)
    message: int = Field(ge=0)
    target: str | None = None
    candidates: list[str] = Field(default_factory=list)


def install(app, secret, known, lock):
    with closing(connect()) as db, db.cursor() as c:
        c.execute("""CREATE TABLE demo_report_links(
            ticket VARCHAR(128) PRIMARY KEY, original VARCHAR(40), revision INT NOT NULL,
            active BOOLEAN NOT NULL) CHARACTER SET utf8mb4""")
        db.commit()

    def require(ok):
        if not ok:
            raise HTTPException(409, "商家信息或关联记录已更新，请重新核对退款")

    @app.post("/lab/report-link/{ticket}", include_in_schema=False)
    def resolve(ticket: str, request: Request, selection: Selection | None = None):
        if request.headers.get("x-demo-support") != secret:
            raise HTTPException(403)
        with lock, closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT ticket_id,order_no,refund_id,status,request_id,idempotency_key
                         FROM tickets WHERE ticket_id=%s AND ticket_kind='user_report' FOR UPDATE""",(ticket,))
            t = c.fetchone()
            require(t and t["ticket_id"] == ticket and (t["order_no"] or "").startswith("PAY-"))
            order = t["order_no"]
            if t["request_id"] or t["idempotency_key"]:
                return {"conflict": True}
            c.execute("SELECT * FROM demo_report_links WHERE ticket=%s", (ticket,))
            link = c.fetchone()
            original = link["original"] if link else t["refund_id"]
            revision = link["revision"] if link else 0
            active = bool(link and link["active"])
            c.execute("SELECT MAX(id) n FROM demo_messages WHERE ticket=%s AND kind='supplement'", (ticket,))
            message = c.fetchone()["n"] or 0
            c.execute("""SELECT refund_id,order_no,amount_minor,created_at,status
                         FROM m5_refund_requests WHERE order_no=%s ORDER BY created_at DESC,refund_id DESC""",(order,))
            rows = [r for r in c.fetchall() if r["order_no"]==order and r["refund_id"] in known]
            ids = [r["refund_id"] for r in rows]
            if original and original not in ids:
                return {"conflict": True}
            if original:
                rows = [r for r in rows if r["refund_id"] == original]
                ids = [original]
            if selection:
                require(t["status"] in ("submitted","investigating") and
                        (selection.order,selection.revision,selection.message)==(order,revision,message))
                target = selection.target
                if target:
                    require(not active and target in ids and selection.candidates == ids)
                else:
                    require(active)
                revision += 1
                active = bool(target)
                c.execute("""INSERT INTO demo_report_links(ticket,original,revision,active)
                             VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE revision=%s,active=%s""",
                          (ticket,original,revision,active,revision,active))
                t["refund_id"] = target or original
                c.execute("UPDATE tickets SET refund_id=%s,status='investigating' WHERE ticket_id=%s",
                          (t["refund_id"],ticket))
                db.commit()
            result = dict(order=order, revision=revision, message=message, rows=rows,
                          editable=t["status"] in ("submitted","investigating"))
            if active:
                require(t["refund_id"] in ids)
                result["refund_id"] = t["refund_id"]
                result["evidence"] = async_refund_evidence(t["refund_id"])
            return result

    def linked(ticket, rid=None):
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT t.refund_id FROM tickets t JOIN demo_report_links l
                         ON l.ticket=t.ticket_id COLLATE utf8mb4_unicode_ci
                         WHERE t.ticket_id=%s AND t.ticket_kind='user_report' AND l.active=1
                         AND t.status IN ('submitted','investigating')""",(ticket,))
            row = c.fetchone()
            return bool(row and row["refund_id"] in known and (rid is None or rid==row["refund_id"]))
    return linked
