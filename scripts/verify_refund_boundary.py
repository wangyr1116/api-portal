"""Run via the disposable followup_lab --chain boundary only."""
import hashlib
import hmac
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch


def check(m, portal, sql):
    from app.channel_faults import configure
    from app.channel_delivery import deliver_one

    def new(delay=0):
        order = "EDGE-" + uuid.uuid4().hex[:12]
        m.seed_order(order, 10000)
        configure(order, delay_ms=delay)
        refund, _ = m.create_refund(order_no=order, amount_minor=3000,
                                    currency="CNY", idempotency_key=order)
        return order, refund["refund_id"]

    def send(event):
        raw = json.dumps(event).encode()
        sig = "sha256=" + hmac.new(m.WEBHOOK_SECRET.encode(),raw,hashlib.sha256).hexdigest()
        return m.handle_webhook(raw,sig)

    def amounts(order):
        row=m.get_order(order)
        return row["reserved_amount_minor"],row["settled_amount_minor"]

    order,rid=new()
    other,second=new()
    first=m.submit_refund(rid)
    another=m.submit_refund(second)
    event=dict(refund_id=rid,event_id=uuid.uuid4().hex,event_seq=1,
               channel_refund_id=first["channel_refund_id"],event_type="refund.succeeded")
    assert send(dict(event,channel_refund_id=another["channel_refund_id"]))[0]==409
    assert send(dict(event,channel_refund_id=None))[0]==409
    assert amounts(order)==(3000,0) and amounts(other)==(3000,0)
    m.settle_channel_batch(0)
    with patch.object(m,"_channel_request",return_value=(200,m.channel_query(another["channel_refund_id"]))):
        try:
            m.query_refund_with_channel(rid)
        except m.M5RefundError as exc:
            assert exc.status_code==409
        else:
            raise AssertionError("wrong query association")
    assert amounts(order)==(3000,0)
    with ThreadPoolExecutor(2) as pool:
        a,b=pool.submit(send,event),pool.submit(m.query_refund_with_channel,rid)
        assert a.result()[0]==200 and b.result()["status"]=="succeeded"
    assert send(event)[1]["duplicate"]
    assert send(dict(event,event_type="refund.failed"))[0]==409
    assert amounts(order)==(0,3000)
    hook=portal+"/api/m5/webhooks/payment"
    assert deliver_one(hook,m.WEBHOOK_SECRET,only=rid)
    assert amounts(order)==(0,3000)
    order,rid=new(1100)
    with patch.object(m,"HTTP_TIMEOUT_SECONDS",0.5):
        lost=m.submit_refund(rid)
    assert lost["status"]=="unknown" and not lost["channel_refund_id"]
    assert sql("SELECT COUNT(*) n FROM m5_channel_refunds WHERE merchant_refund_id=%s",(rid,))["n"]==1
    m.settle_channel_batch(0)
    assert amounts(order)==(3000,0)
    assert m.query_refund_with_channel(rid)["status"]=="succeeded"
    assert deliver_one(hook,m.WEBHOOK_SECRET,only=rid)
    assert amounts(order)==(0,3000)
    return dict(binding="ok", duplicate="ok", concurrent_settlement="once",
                transport_timeout="queried_by_merchant_refund", late_callback="once")
