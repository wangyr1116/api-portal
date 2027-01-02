"""Single-process demo controls. Fault configuration never enters investigation payloads."""
from contextlib import closing
from threading import RLock
from typing import Literal
from uuid import UUID

from time import sleep, monotonic
from datetime import timedelta
from secrets import choice
from threading import Thread
from fastapi import BackgroundTasks, Request, HTTPException
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from . import m5_async_refunds as m, m5_jobs, channel_delivery, channel_faults
from .db import connect
from .tickets import create_async_refund_ticket


class Plan(BaseModel):
    target: Literal["pay_timeout", "pay_reject", "submit_timeout", "queue", "scheduled", "callback", "delivery_fail", "blind", "off"]


class Refund(BaseModel):
    request: UUID
    amount: int = Field(strict=True, ge=1, le=10000000)


def install(app, origin, secret):
    lock = RLock()
    plan = {"target": "off"}
    ledger = {}
    issued = set()
    paused = {}
    attention = set()
    known = set()
    from .demo_report_links import install as install_links
    linked = install_links(app, secret, known, lock)
    cases = ("queue", "scheduled", "submit_timeout", "callback", "delivery_fail")
    blind = {}
    inspected = set()

    @app.post("/lab/reveal/{rid}", include_in_schema=False)
    def reveal(rid: str, request: Request):
        check(request)
        if rid not in blind or rid not in inspected:
            raise HTTPException(409,"请先在工作台完成查证")
        return {"case":blind[rid]}
    workers = {}
    heartbeats = {}

    def observe(rid):
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT job_id, status, attempts, available_at<=%s due,
                         TIMESTAMPDIFF(SECOND,created_at,NOW(6)) age
                         FROM m5_jobs WHERE aggregate_id=%s AND job_type='submit_refund'""",
                      (m5_jobs._now(),rid))
            jobs = list(c.fetchall())
            if len(jobs)!=1:
                raise HTTPException(409,"无法唯一定位任务")
            job = jobs[0]
            c.execute("""SELECT COUNT(DISTINCT aggregate_id) n FROM m5_jobs
                         WHERE job_type='submit_refund' AND aggregate_id<>%s
                         AND status='pending' AND available_at<=%s""",(rid,m5_jobs._now()))
            others = c.fetchone()["n"]
            c.execute("""SELECT direction,http_status,demo_elapsed_us FROM m5_refund_attempts
                         WHERE refund_id=%s ORDER BY attempt_id""",(rid,))
            calls = list(c.fetchall())
            c.execute("""SELECT status,attempts FROM m5_channel_outbox
                         WHERE refund_id=%s""",(rid,))
            delivery = list(c.fetchall())
        worker = workers.get(rid)
        beat = heartbeats.get(rid)
        return dict(refund_id=rid,job=job,others_due=others,delivery=delivery,calls=calls,
                    alive=worker.is_alive() if worker else None,
                    heartbeat_age_ms=int(1000*(monotonic()-beat)) if beat else None)

    @app.get("/lab/observations/{ticket}/{rid}", include_in_schema=False)
    def observations(ticket: str, rid: str, request: Request):
        if request.headers.get("x-demo-support") != secret or (ticket not in issued and not linked(ticket, rid)):
            raise HTTPException(403)
        with lock:
            if rid not in known or (progress(rid)["ticket_id"] != ticket and not linked(ticket, rid)):
                raise HTTPException(409)
            data = observe(rid)
            inspected.add(rid)
            return data

    def run_worker(rid, stop=False):
        # One short-lived consumer per sandbox refund, separate from the HTTP handler.
        errors = []
        def consume():
            try:
                for _ in range(4):
                    heartbeats[rid] = monotonic()
                    sleep(.25)
                if not stop:
                    dispatch(rid)
            except Exception as exc:
                errors.append(exc)
        thread = Thread(target=consume, name="refund-"+rid, daemon=True)
        workers[rid] = thread
        thread.start()
        thread.join()
        if errors:
            raise errors[0]

    def check(req):
        if req.headers.get("origin") != origin:
            raise HTTPException(403, "请从本地演示页面操作")

    @app.middleware("http")
    async def landing(request: Request, call_next):
        if request.url.path == "/" and "debug" not in request.query_params:
            return RedirectResponse("/report?view=orders")
        return await call_next(request)

    @app.get("/lab/settings", include_in_schema=False)
    def settings():
        with lock:
            with closing(connect()) as db, db.cursor() as c:
                c.execute("SELECT refund_id FROM m5_refund_requests WHERE status IN ('succeeded','failed')")
                final = {r["refund_id"] for r in c.fetchall()}
            return dict(plan, paused=[rid for rid in paused if rid not in final and paused[rid]=="callback" and (rid not in blind or rid in inspected)],
                        trials=[dict(id=rid,ready=rid in inspected) for rid in reversed(blind)][:8])

    @app.post("/lab/settings", include_in_schema=False)
    def set_plan(body: Plan, request: Request):
        check(request)
        with lock:
            plan["target"] = body.target
            return settings()

    @app.get("/lab/issued/{ticket}", include_in_schema=False)
    def allowed(ticket: str, request: Request):
        if request.headers.get("x-demo-support") != secret:
            raise HTTPException(403)
        return {"issued": ticket in issued or linked(ticket)}

    def dispatch(rid):
        token = m.merchant_escalation.set(True)
        try:
            job = m5_jobs.process_one(worker_id="demo-worker", submit_for=rid)
        finally:
            m.merchant_escalation.reset(token)
        if not job or job["status"] != "succeeded":
            raise HTTPException(409, "任务尚未完成，请检查任务记录")
        m.settle_channel_batch(0)

    @app.post("/lab/unavailable", include_in_schema=False)
    def unavailable():
        return Response(status_code=503)

    def notify(rid, *, expect_retry=False):
        endpoint = "/lab/unavailable" if expect_retry else "/api/m5/webhooks/payment"
        if not channel_delivery.deliver_one(origin+endpoint, m.WEBHOOK_SECRET, only=rid):
            raise HTTPException(409, "未找到可投递的通知，请核对原单")
        delivery = observe(rid)["delivery"]
        if expect_retry and len(delivery)==1 and delivery[0]["status"]=="pending":
            return
        if (len(delivery)!=1 or delivery[0]["status"]!="sent"
                or m.get_refund(rid)["status"] not in m.TERMINAL_STATUSES):
            attention.add(rid)
            paused[rid]="callback"
            raise HTTPException(409, "尚未确认通知送达和退款终态，请核对投递记录")

    @app.post("/lab/resume/{rid}", include_in_schema=False)
    def resume(rid: str, request: Request):
        check(request)
        with lock:
            if rid not in paused:
                raise HTTPException(409, "任务已恢复")
            if paused[rid] == "queue":
                raise HTTPException(409, "请从技术工作台查证后恢复消费")
            if not m.get_refund(rid).get("channel_refund_id"):
                m.query_refund_with_channel(rid)
            notify(rid)
            attention.discard(rid)
            del paused[rid]
            return settings()

    @app.post("/lab/dispatch/{ticket}/{rid}", include_in_schema=False)
    def release(ticket: str, rid: str, request: Request):
        if request.headers.get("x-demo-support") != secret or (ticket not in issued and not linked(ticket, rid)):
            raise HTTPException(403)
        with lock:
            if paused.get(rid) != "queue":
                raise HTTPException(409, "任务已变化，请刷新原单")
            obs = observe(rid)
            if (obs["alive"] is not False or obs["heartbeat_age_ms"] is None
                    or obs["heartbeat_age_ms"] < 1000 or not obs["job"]["due"] or obs["calls"]):
                raise HTTPException(409,"消费进程或调度状态待核实")
            with closing(connect()) as db, db.cursor() as c:
                c.execute("""SELECT j.job_id FROM tickets t JOIN m5_refund_requests r
                         ON t.refund_id COLLATE utf8mb4_unicode_ci=r.refund_id
                         AND t.order_no COLLATE utf8mb4_unicode_ci=r.order_no
                         JOIN m5_jobs j ON j.aggregate_id=r.refund_id
                         WHERE t.ticket_id=%s AND r.refund_id=%s AND r.status='pending'
                         AND t.status IN ('submitted','investigating') AND t.ticket_kind IN ('async_refund','user_report')
                         AND j.job_type='submit_refund' AND j.status='pending' AND j.attempts=0
                         AND NOT EXISTS(SELECT 1 FROM m5_refund_attempts WHERE refund_id=r.refund_id)""",
                          (ticket, rid))
                if len(c.fetchall()) != 1:
                    raise HTTPException(409, "未确认唯一待领取任务")
            run_worker(rid)
            paused[rid] = "callback"
            notify(rid)
            attention.discard(rid)
            del paused[rid]
            return {"refund_id":rid}

    @app.post("/lab/orders/{order}/refund")
    def refund(order: str, body: Refund, request: Request, tasks: BackgroundTasks):
        check(request)
        key = str(body.request)
        with lock:
            with closing(connect()) as db, db.cursor() as c:
                c.execute("SELECT order_no FROM demo_checkout WHERE order_no=%s AND state='paid' AND integrated=1", (order,))
                found = c.fetchone()
                if not found or found["order_no"] != order:
                    raise HTTPException(409, "请核实原付款")
            if key in ledger:
                prior, amount, rid = ledger[key]
                if (prior,amount) != (order,body.amount):
                    raise HTTPException(409, "退款参数有变化")
                return {"refund_id":rid}
            try:
                row, created = m.create_refund(order_no=order, amount_minor=body.amount,
                                               currency="CNY", idempotency_key=key)
            except m.M5RefundError as exc:
                raise HTTPException(exc.status_code, exc.message) from exc
            rid = row["refund_id"]
            ledger[key] = (order,body.amount,rid)
            if not created:
                return {"refund_id":rid}
            fault = plan["target"]
            if fault in cases or fault=="blind":
                if fault=="blind":
                    fault = choice(cases)
                    blind[rid] = fault
                plan["target"] = "off"
            else:
                fault = "off"
            known.add(rid)
            tasks.add_task(process, rid, key, fault)
            return {"refund_id":rid}

    def process(rid, key, fault):
        # Pace actual sandbox operations, independent of the browser.
        try:
            if fault == "submit_timeout":
                channel_faults.configure(key, response="504")
            elif fault == "scheduled":
                due = m5_jobs._now()+timedelta(seconds=45)
                with closing(connect()) as db, db.cursor() as c:
                    c.execute("""UPDATE m5_jobs SET available_at=%s WHERE aggregate_id=%s
                                 AND job_type='submit_refund' AND status='pending'""",(due,rid))
                    db.commit()
                sleep(2)
                with lock:
                    attention.add(rid)
                sleep(max(0, (due-m5_jobs._now()).total_seconds()))
                fault = "off"
            run_worker(rid, stop=fault=="queue")
            if fault == "queue":
                sleep(1)
                with lock:
                    paused[rid] = "queue"
                    attention.add(rid)
                return
            sleep(1.5)
            with lock:
                if fault == "off":
                    notify(rid)
                    attention.discard(rid)
                else:
                    if fault == "delivery_fail":
                        notify(rid, expect_retry=True)
                    paused[rid] = "callback"
                    attention.add(rid)
            if fault in ("callback","delivery_fail"):
                # Short demonstration window, then retry through the normal signed receiver.
                sleep(45)
                with lock:
                    if paused.get(rid)=="callback":
                        notify(rid)
                        attention.discard(rid)
                        del paused[rid]
        except Exception:
            with lock:
                attention.add(rid)
            raise

    @app.get("/lab/refunds/{rid}/progress")
    def progress(rid: str):
        with lock, closing(connect()) as db, db.cursor() as c:
            if rid not in known:
                raise HTTPException(404, "未找到本次演示的退款记录")
            c.execute("SELECT status,amount_minor,created_at FROM m5_refund_requests WHERE refund_id=%s",(rid,))
            row = c.fetchone()
            c.execute("SELECT status,available_at FROM m5_jobs WHERE aggregate_id=%s AND job_type='submit_refund'",(rid,))
            job = c.fetchone() or {}
            row["job"] = job.get("status")
            row["scheduled"] = row["job"]=="pending" and job["available_at"]>m5_jobs._now()
            c.execute("""SELECT t.ticket_id FROM tickets t
                         LEFT JOIN demo_report_links l ON l.ticket=t.ticket_id COLLATE utf8mb4_unicode_ci
                         WHERE t.refund_id=%s AND (t.ticket_kind='async_refund' OR l.active=1)
                         ORDER BY (t.ticket_kind='async_refund') DESC,t.created_at DESC,t.ticket_id DESC LIMIT 1""",(rid,))
            row["ticket_id"] = (c.fetchone() or {}).get("ticket_id")
            c.execute("""SELECT direction,http_status,created_at FROM m5_refund_attempts
                         WHERE refund_id=%s ORDER BY attempt_id""",(rid,))
            row["events"] = list(c.fetchall())
            row["attention"] = rid in attention and row["status"] not in ("succeeded","failed")
            return row

    @app.post("/lab/refunds/{rid}/escalate")
    def escalate(rid: str, request: Request):
        check(request)
        with lock:
            snapshot = progress(rid)
            if snapshot["ticket_id"]:
                return {"ticket_id":snapshot["ticket_id"]}
            if not snapshot["attention"]:
                raise HTTPException(409, "退款状态已更新，请刷新进度")
            with closing(connect()) as db, db.cursor() as c:
                ticket = create_async_refund_ticket(c, rid, "退款进度待核实")
                c.execute("UPDATE tickets SET description=%s WHERE ticket_id=%s",
                          ("商家反馈退款尚未到账，请核对处理进度。",ticket))
                db.commit()
            issued.add(ticket)
            return {"ticket_id":ticket}

    @app.get("/lab/history/{order}")
    def history(order: str):
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT r.order_no,r.refund_id,r.amount_minor,r.status
                         FROM m5_refund_requests r JOIN demo_checkout d
                         ON d.order_no COLLATE utf8mb4_unicode_ci=r.order_no
                         WHERE d.integrated=1 AND r.order_no=%s ORDER BY r.created_at DESC""",(order,))
            return {"ok":True,"data":list(c.fetchall())}

    @app.get("/lab/transactions")
    def transactions():
        with closing(connect()) as db, db.cursor() as c:
            c.execute("""SELECT p.order_no,p.state,p.amount,p.incident,p.ticket_id,
                         w.reserved_amount_minor reserved,w.settled_amount_minor settled
                         FROM demo_checkout p LEFT JOIN m5_wallet_orders w ON p.order_no COLLATE utf8mb4_unicode_ci=w.order_no
                         WHERE p.integrated=1 ORDER BY p.created DESC""")
            rows = list(c.fetchall())
            c.execute("""SELECT r.order_no,r.refund_id,r.amount_minor,r.status,
                    (SELECT t.ticket_id FROM tickets t
                     LEFT JOIN demo_report_links l ON l.ticket=t.ticket_id COLLATE utf8mb4_unicode_ci
                     WHERE t.refund_id COLLATE utf8mb4_unicode_ci=r.refund_id
                     AND (t.ticket_kind='async_refund' OR l.active=1)
                     ORDER BY (t.ticket_kind='async_refund') DESC,t.created_at DESC,t.ticket_id DESC LIMIT 1) ticket_id
                    FROM m5_refund_requests r JOIN demo_checkout d ON d.order_no COLLATE utf8mb4_unicode_ci=r.order_no
                    WHERE d.integrated=1 ORDER BY r.created_at DESC""")
            by_order = {}
            for item in c.fetchall():
                item["attention"] = item["refund_id"] in attention and item["status"] not in ("succeeded","failed")
                by_order.setdefault(item["order_no"],[]).append(item)
            for row in rows:
                row["refunds"] = by_order.get(row["order_no"],[])
            return rows

    return lock, plan
