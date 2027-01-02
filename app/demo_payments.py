"""Local checkout fixtures, installed only by the disposable demo launcher."""
from contextlib import closing
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from .db import connect
from .tickets import _generate_ticket_id


class Checkout(BaseModel):
    request: str = Field(pattern=r"^[0-9a-f-]{36}$")
    amount: int = Field(strict=True, gt=0, le=10000000)
    outcome: Literal["paid", "timeout", "rejected"] = "paid"
    integrated: bool = False


class Action(BaseModel):
    action: Literal["pay", "check", "escalate"]


def register(app, origin, flow):
    lock, plan = flow
    with closing(connect()) as db, db.cursor() as c:
        c.execute("""CREATE TABLE demo_checkout (
            order_no VARCHAR(40) PRIMARY KEY, request_key CHAR(36) UNIQUE NOT NULL,
            amount INT NOT NULL, integrated BOOL NOT NULL DEFAULT 0, outcome VARCHAR(12) NOT NULL, state VARCHAR(12) NOT NULL,
            incident VARCHAR(40) UNIQUE, ticket_id VARCHAR(40) UNIQUE,
            created DATETIME(6) DEFAULT CURRENT_TIMESTAMP(6)
        )""")
        db.commit()

    def local(req):
        if req.headers.get("origin") != origin:
            raise HTTPException(403, "请从商家门户操作")

    def fetch(c, order):
        c.execute("SELECT * FROM demo_checkout WHERE order_no=%s FOR UPDATE", (order,))
        row = c.fetchone()
        if not row:
            raise HTTPException(404, "找不到订单")
        return row

    @app.get("/lab/checkout")
    def orders():
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT order_no,amount,state,incident,ticket_id,outcome
                         FROM demo_checkout ORDER BY created DESC""")
            return list(c.fetchall())

    @app.post("/lab/checkout")
    def create(body: Checkout, request: Request):
        local(request)
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""INSERT INTO demo_checkout(order_no,request_key,amount,outcome,state,integrated)
                         VALUES(%s,%s,%s,%s,'new',%s) ON DUPLICATE KEY UPDATE request_key=request_key""",
                      ("PAY-"+uuid4().hex[:14], body.request, body.amount, body.outcome, body.integrated))
            c.execute("SELECT * FROM demo_checkout WHERE request_key=%s", (body.request,))
            row = c.fetchone()
            if not row or row["amount"] != body.amount or bool(row["integrated"]) != body.integrated or (not body.integrated and row["outcome"] != body.outcome):
                raise HTTPException(409, "订单参数有变化，请先刷新订单列表")
            db.commit()
            return {"order_no": row["order_no"]}

    @app.post("/lab/checkout/{order}")
    def update(order: str, body: Action, request: Request):
        local(request)
        with lock, closing(connect()) as db, db.cursor() as c:
            consumed = False
            row = fetch(c, order)
            state, ticket, incident = row["state"], row["ticket_id"], row["incident"]
            if body.action == "pay" and state == "new":
                state = row["outcome"]
                if row["integrated"]:
                    state = {"pay_timeout":"timeout","pay_reject":"rejected"}.get(plan["target"], "paid")
                    consumed = state != "paid"
                    c.execute("UPDATE demo_checkout SET outcome=%s WHERE order_no=%s", (state,order))
                if state != "paid":
                    incident = "F-" + uuid4().hex[:12]
            elif body.action == "check" and state == "timeout":
                # Fixture: the channel accepted the payment, but the response was lost.
                state = "paid"
            elif body.action == "escalate" and not ticket:
                if not incident:
                    raise HTTPException(409, "该订单没有付款故障")
                ticket = _generate_ticket_id()
                reason = "付款响应超时" if row["outcome"] == "timeout" else "付款被渠道拒绝"
                c.execute("""INSERT INTO tickets(ticket_id,ticket_kind,order_no,description,status)
                             VALUES(%s,'payment',%s,%s,'submitted')""",
                          (ticket, row["order_no"], reason + "，请核对支付记录。"))
                c.execute("""INSERT INTO ticket_evidence_links
                             (ticket_id,evidence_type,evidence_ref,source,discovered_by)
                             VALUES(%s,'order',%s,'initial_failure','portal')""",
                          (ticket, row["order_no"]))
            if state == "paid" and row["state"] != "paid":
                if row["integrated"]:
                    c.execute("INSERT INTO m5_wallet_orders(order_no,total_amount_minor,currency) VALUES(%s,%s,'CNY')",
                              (row["order_no"],row["amount"]))
                else:
                    c.execute("INSERT INTO sandbox_orders(order_no,status,total_amount_minor) VALUES(%s,'paid',%s)",
                              (row["order_no"],row["amount"]))
            c.execute("UPDATE demo_checkout SET state=%s,incident=%s,ticket_id=%s WHERE order_no=%s",
                      (state, incident, ticket, row["order_no"]))
            db.commit()
            if consumed:
                plan["target"] = "off"
            return {"state": state, "ticket_id": ticket, "incident": incident}
