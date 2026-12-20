"""API 接入门户：M1 注册失败证据/工单，M1.5 退款沙箱。"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from .db import (
    find_failure_by_idempotency_key,
    get_request_failure,
    ping,
    save_request_failure,
)
from .evidence import (
    build_refund_validation_evidence,
    build_validation_evidence,
)
from .refunds import (
    RefundError,
    RefundPersistenceError,
    create_refund,
    get_order,
    get_refund,
    get_refund_by_idempotency_key,
    list_order_refunds,
    list_orders,
)
from .tickets import (
    add_evidence_link,
    create_ticket,
    create_user_report,
    get_ticket,
    list_evidence_links,
    list_tickets,
    verify_ticket,
)
from .agent_runs import (
    finalize_run,
    generate_run_id,
    list_runs,
    start_run,
)
from .agent_replay import ReplayCaseConflict, ReplayCaseNotFound, execute_replay_case
from .m5_async_refunds import channel_app as m5_channel_app
from .m5_async_refunds import router as m5_router
from .m5_jobs import router as m5_jobs_router
from .observability import instrument_app, setup_logging

setup_logging("api-portal")
logger = logging.getLogger("api_portal")

app = FastAPI(title="API 接入门户 M1.5", version="0.2.0")
instrument_app(app, service="api-portal")
instrument_app(m5_channel_app, service="m5-mock-channel")
app.include_router(m5_router)
app.include_router(m5_jobs_router)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SANDBOX_REGISTRATION_PATH = "/api/sandbox/registrations"
SANDBOX_REFUNDS_PATH = "/api/sandbox/refunds"
EMAIL_PATTERN = r"^[^\s@]+@[^\s@]+\.[^\s@]+$"


class SandboxRegistrationRequest(BaseModel):
    # 隔离校验入口：只验证格式，不创建真实账号。
    email: str = Field(pattern=EMAIL_PATTERN)


class RefundCreateRequest(BaseModel):
    order_no: str = Field(min_length=1, max_length=40)
    amount_minor: int
    currency: Literal["CNY"]

    @field_validator("order_no")
    @classmethod
    def strip_order_no(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("订单号不能为空")
        return value

    @field_validator("amount_minor", mode="before")
    @classmethod
    def reject_non_integer_amount(cls, value):
        # JSON true/false 在 Python 中是 bool，而 bool 是 int 子类，必须先排除。
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("amount_minor 必须是整数，单位为分")
        if value <= 0:
            raise ValueError("amount_minor 必须大于 0")
        return value


class TicketCreateRequest(BaseModel):
    request_id: str | None = Field(default=None, max_length=32)
    description: str = Field(min_length=1, max_length=2000)
    submission_key: str | None = Field(default=None, max_length=80)
    order_no: str | None = Field(default=None, max_length=40)
    refund_id: str | None = Field(default=None, max_length=40)
    idempotency_key: str | None = Field(default=None, max_length=80)

    @field_validator("request_id", "description", "submission_key", "order_no", "refund_id", "idempotency_key")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def require_description_or_identifier(self):
        if not self.description and not any(
            [self.request_id, self.order_no, self.refund_id, self.idempotency_key]
        ):
            raise ValueError("问题描述或至少一个业务标识不能为空")
        return self


class TicketVerificationRequest(BaseModel):
    result: Literal["confirmed", "failed"]


class TicketEvidenceLinkRequest(BaseModel):
    evidence_type: Literal["request_failure", "refund", "order", "idempotency_key"]
    evidence_ref: str = Field(min_length=1, max_length=128)
    source: Literal["initial_failure", "user_provided", "discovered", "controlled_replay"] = "discovered"
    discovered_by: Literal["portal", "workflow", "agent", "evaluation", "system"] = "workflow"


class AgentRunStartRequest(BaseModel):
    run_id: str | None = Field(default=None, max_length=40)
    task_id: str | None = Field(default=None, max_length=64)
    action: str | None = Field(default=None, max_length=64)


class AgentRunFinalizeRequest(BaseModel):
    status: Literal["replay_passed", "replay_failed", "blocked", "failed"]
    diagnosis: str | None = Field(default=None, max_length=4000)
    error_code: str | None = Field(default=None, max_length=64)
    action: str | None = Field(default=None, max_length=64)
    replay_case: str | None = Field(default=None, max_length=64)
    replay_request: dict | None = None
    replay_response: dict | None = None
    assertions: list[dict] | None = None
    error_message: str | None = Field(default=None, max_length=2000)


class ReplayCaseExecuteRequest(BaseModel):
    case_type: Literal[
        "amount_exceeded_corrected",
        "unknown_result_replay",
        "idempotency_conflict_query",
    ]
    request_id: str = Field(min_length=32, max_length=32)
    run_id: str = Field(min_length=1, max_length=40)


async def _persist_failure(request: Request, status_code: int, evidence: dict):
    """证据独立入库；返回 request_id，入库失败时返回 None。"""
    request_id = uuid.uuid4().hex
    record = {
        "request_id": request_id,
        "method": request.method,
        "route": request.url.path,
        "status_code": status_code,
        **evidence,
    }
    try:
        await run_in_threadpool(save_request_failure, record)
    except Exception:  # noqa: BLE001 - 入库失败时不能把未持久化 ID 交给前端。
        logger.exception("失败证据入库失败，内部 request_id=%s", request_id)
        return None
    return request_id


@app.get("/api/health")
def health():
    try:
        ping()
        return {"ok": True, "mysql": True}
    except Exception:  # noqa: BLE001 - 健康检查需要把连接失败返回给本地开发者。
        logger.exception("MySQL 健康检查失败")
        return JSONResponse(
            status_code=503,
            content={"ok": False, "mysql": False, "error": type(exc).__name__},
        )


@app.post(SANDBOX_REGISTRATION_PATH)
def sandbox_registration(payload: SandboxRegistrationRequest):
    """合法请求只返回成功；M1 不创建用户，也不保存成功调用记录。"""
    return {
        "ok": True,
        "accepted": True,
        "email_domain": payload.email.split("@", 1)[1],
        "executed_by": "isolated_registration_validator",
    }


@app.post(SANDBOX_REFUNDS_PATH)
def create_sandbox_refund(
    payload: RefundCreateRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
):
    key = idempotency_key.strip()
    if not key:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "error_code": "VALIDATION_ERROR",
                "error": "Idempotency-Key 不能为空。",
            },
        )

    try:
        refund, created = create_refund(
            order_no=payload.order_no,
            amount_minor=payload.amount_minor,
            currency=payload.currency,
            idempotency_key=key,
        )
    except RefundError:
        # 业务异常由统一 exception handler 保存证据并生成 request_id。
        raise

    return JSONResponse(
        status_code=201 if created else 200,
        content={"ok": True, "created": created, "data": refund},
    )


@app.get("/api/sandbox/orders")
def get_sandbox_orders():
    try:
        return {"ok": True, "data": list_orders()}
    except Exception:  # noqa: BLE001
        logger.exception("查询退款沙箱订单列表失败")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "订单列表查询失败。"},
        )


@app.get("/api/sandbox/orders/{order_no}")
def get_sandbox_order(order_no: str):
    order = get_order(order_no.strip())
    if order is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "ORDER_NOT_FOUND", "error": "订单不存在。"},
        )
    return {"ok": True, "data": order}


@app.get("/api/sandbox/orders/{order_no}/refunds")
def get_order_refunds(order_no: str):
    try:
        refunds = list_order_refunds(order_no.strip())
    except LookupError:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "ORDER_NOT_FOUND", "error": "订单不存在。"},
        )
    return {"ok": True, "data": refunds}


@app.get("/api/sandbox/refunds/{refund_id}")
def get_sandbox_refund(refund_id: str):
    refund = get_refund(refund_id.strip())
    if refund is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "REFUND_NOT_FOUND", "error": "退款单不存在。"},
        )
    return {"ok": True, "data": refund}


@app.get("/api/sandbox/refunds/by-idempotency-key/{idempotency_key}")
def get_refund_by_key(idempotency_key: str):
    refund = get_refund_by_idempotency_key(idempotency_key.strip())
    if refund is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "REFUND_NOT_FOUND", "error": "幂等键对应退款不存在。"},
        )
    return {"ok": True, "data": refund}


@app.get("/api/request-failures/{request_id}")
def get_failure_by_request_id(request_id: str):
    failure = get_request_failure(request_id.strip())
    if failure is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "FAILURE_NOT_FOUND", "error": "失败证据不存在。"},
        )
    return {"ok": True, "data": failure}


@app.get("/api/request-failures/by-idempotency-key/{idempotency_key}")
def get_failure_by_idempotency_key(idempotency_key: str):
    failure = find_failure_by_idempotency_key(idempotency_key.strip())
    if failure is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "FAILURE_NOT_FOUND", "error": "幂等键对应失败证据不存在。"},
        )
    return {"ok": True, "data": failure}


@app.exception_handler(RequestValidationError)
async def capture_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == SANDBOX_REGISTRATION_PATH:
        raw_body = await request.body()
        evidence = build_validation_evidence(raw_body=raw_body, errors=exc.errors())
        request_id = await _persist_failure(request, 422, evidence)
        if request_id is None:
            return JSONResponse(
                status_code=500,
                content={
                    "ok": False,
                    "request_id": None,
                    "error": "失败证据保存失败，请检查 MySQL 连接后重试。",
                },
            )

        return JSONResponse(
            status_code=422,
            headers={"X-Request-ID": request_id},
            content={
                "ok": False,
                "request_id": request_id,
                "status_code": 422,
                "error_code": evidence["error_code"],
                "error": evidence["error_summary"],
                "field_errors": evidence["field_errors"],
                "observed_fields": evidence["observed_fields"],
            },
        )

    if request.url.path == SANDBOX_REFUNDS_PATH:
        raw_body = await request.body()
        idempotency_key = request.headers.get("idempotency-key")
        evidence = build_refund_validation_evidence(
            raw_body=raw_body,
            errors=exc.errors(),
            idempotency_key=idempotency_key,
        )
        request_id = await _persist_failure(request, 422, evidence)
        if request_id is None:
            return JSONResponse(
                status_code=500,
                content={
                    "ok": False,
                    "request_id": None,
                    "error": "失败证据保存失败，请检查 MySQL 连接后重试。",
                },
            )

        return JSONResponse(
            status_code=422,
            headers={"X-Request-ID": request_id},
            content={
                "ok": False,
                "request_id": request_id,
                "status_code": 422,
                "error_code": evidence["error_code"],
                "error": evidence["error_summary"],
                "field_errors": evidence["field_errors"],
                "observed_fields": evidence["observed_fields"],
                "business_context": evidence["business_context"],
            },
        )

    return await request_validation_exception_handler(request, exc)


@app.exception_handler(RefundError)
async def handle_refund_error(request: Request, exc: RefundError):
    observed_fields = []
    if "order_no" in exc.context:
        observed_fields.append("order_no")
    if "requested_amount_minor" in exc.context:
        observed_fields.append("amount_minor")
    if "currency" in exc.context:
        observed_fields.append("currency")

    evidence = {
        "error_code": exc.error_code,
        "error_summary": exc.message,
        "field_errors": [
            {
                "field": exc.field,
                "error_type": exc.error_code,
                "message": exc.message,
            }
        ],
        "observed_fields": observed_fields,
        "missing_fields": [],
        "business_context": exc.context,
    }
    request_id = await _persist_failure(request, exc.status_code, evidence)
    if request_id is None:
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "request_id": None,
                "error": "退款失败，且失败证据保存失败；请检查 MySQL 后使用相同幂等键和参数查询/重试。",
            },
        )

    return JSONResponse(
        status_code=exc.status_code,
        headers={"X-Request-ID": request_id},
        content={
            "ok": False,
            "request_id": request_id,
            "status_code": exc.status_code,
            "error_code": exc.error_code,
            "error": exc.message,
            "business_context": exc.context,
        },
    )


@app.exception_handler(RefundPersistenceError)
async def handle_refund_persistence_error(request: Request, exc: RefundPersistenceError):
    logger.exception("退款持久化失败: %s", exc)
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "error_code": "REFUND_PERSISTENCE_ERROR",
            "error": str(exc),
        },
    )


@app.post("/api/tickets")
def create_portal_ticket(payload: TicketCreateRequest):
    try:
        if payload.request_id:
            ticket, created = create_ticket(payload.request_id, payload.description)
        else:
            ticket, created = create_user_report(
                payload.description,
                submission_key=payload.submission_key,
                order_no=payload.order_no,
                refund_id=payload.refund_id,
                idempotency_key=payload.idempotency_key,
            )
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    except LookupError:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": "未知 request_id，无法创建工单。"},
        )
    except Exception:  # noqa: BLE001 - 其他数据库错误保留为服务端错误，不伪装成重复建单。
        logger.exception("创建工单失败 request_id=%s", payload.request_id)
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "工单保存失败，请查看服务端日志。"},
        )

    return JSONResponse(
        status_code=201 if created else 200,
        content={"ok": True, "created": created, "data": ticket},
    )


@app.get("/api/tickets")
def get_tickets(status: str | None = None):
    try:
        return {"ok": True, "data": list_tickets(status)}
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error_code": "VALIDATION_ERROR", "error": str(exc)},
        )
    except Exception:  # noqa: BLE001
        logger.exception("查询工单列表失败")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "工单列表查询失败。"},
        )


@app.get("/api/tickets/{ticket_id}")
def get_ticket_detail(ticket_id: str):
    ticket = get_ticket(ticket_id.strip())
    if ticket is None:
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "工单不存在。"}
        )
    return {"ok": True, "data": ticket}


@app.get("/api/tickets/{ticket_id}/evidence-links")
def get_ticket_evidence_links(ticket_id: str):
    if get_ticket(ticket_id.strip()) is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})
    return {"ok": True, "data": list_evidence_links(ticket_id.strip())}


@app.post("/api/tickets/{ticket_id}/evidence-links")
def create_ticket_evidence_link(ticket_id: str, payload: TicketEvidenceLinkRequest):
    ticket_id = ticket_id.strip()
    if get_ticket(ticket_id) is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})
    try:
        link = add_evidence_link(
            ticket_id,
            payload.evidence_type,
            payload.evidence_ref.strip(),
            source=payload.source,
            discovered_by=payload.discovered_by,
        )
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    return {"ok": True, "data": link}


@app.get("/api/tickets/{ticket_id}/failure")
def get_ticket_failure(ticket_id: str):
    ticket = get_ticket(ticket_id.strip())
    if ticket is None:
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "工单不存在。"}
        )

    if not ticket.get("request_id"):
        return {"ok": True, "data": None}

    failure = get_request_failure(ticket["request_id"])
    if failure is None:
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "关联失败证据不存在。"}
        )
    return {"ok": True, "data": failure}


@app.post("/api/tickets/{ticket_id}/verification")
def verify_portal_ticket(ticket_id: str, payload: TicketVerificationRequest):
    try:
        ticket, changed = verify_ticket(ticket_id.strip(), payload.result)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error_code": "VALIDATION_ERROR", "error": str(exc)},
        )
    if ticket is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})
    return {"ok": True, "changed": changed, "data": ticket}


@app.get("/api/tickets/{ticket_id}/agent-runs")
def get_ticket_agent_runs(ticket_id: str):
    if get_ticket(ticket_id.strip()) is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})
    return {"ok": True, "data": list_runs(ticket_id.strip())}


@app.post("/api/tickets/{ticket_id}/agent-runs")
def start_ticket_agent_run(ticket_id: str, payload: AgentRunStartRequest):
    ticket_id = ticket_id.strip()
    if get_ticket(ticket_id) is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})

    run_id = (payload.run_id or generate_run_id()).strip()
    try:
        run, created = start_run(
            ticket_id=ticket_id,
            run_id=run_id,
            task_id=payload.task_id,
            action=payload.action,
        )
    except LookupError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "工单不存在。"})
    except ValueError as exc:
        return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
    except Exception:  # noqa: BLE001
        logger.exception("创建 AgentRun 失败 ticket_id=%s", ticket_id)
        return JSONResponse(status_code=500, content={"ok": False, "error": "AgentRun 创建失败。"})

    return JSONResponse(status_code=201 if created else 200,
                        content={"ok": True, "created": created, "data": run})


@app.post("/api/agent/runs/{run_id}/finalize")
def finalize_ticket_agent_run(run_id: str, payload: AgentRunFinalizeRequest):
    try:
        run, updated, ticket_changed = finalize_run(
            run_id.strip(),
            status=payload.status,
            diagnosis=payload.diagnosis,
            error_code=payload.error_code,
            action=payload.action,
            replay_case=payload.replay_case,
            replay_request=payload.replay_request,
            replay_response=payload.replay_response,
            assertions=payload.assertions,
            error_message=payload.error_message,
        )
    except LookupError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "AgentRun 不存在。"})
    except Exception:  # noqa: BLE001
        logger.exception("回填 AgentRun 失败 run_id=%s", run_id)
        return JSONResponse(status_code=500, content={"ok": False, "error": "AgentRun 回填失败。"})

    status_code = 200 if updated else 200
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": True,
            "updated": updated,
            "ticket_status_changed": ticket_changed,
            "data": run,
        },
    )


@app.post("/api/agent/replay-cases/execute")
def execute_agent_replay_case(payload: ReplayCaseExecuteRequest):
    try:
        result = execute_replay_case(
            case_type=payload.case_type,
            request_id=payload.request_id,
            run_id=payload.run_id,
        )
    except ReplayCaseNotFound:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "REQUEST_NOT_FOUND", "error": "失败证据或执行记录不存在。"},
        )
    except ReplayCaseConflict as exc:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "error_code": "REPLAY_CASE_CONFLICT", "error": str(exc)},
        )
    except Exception:  # noqa: BLE001
        logger.exception("受控复测用例执行失败 request_id=%s", payload.request_id)
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error_code": "REPLAY_CASE_ERROR", "error": "复测用例执行异常。"},
        )

    # 业务断言失败也通过 200 + status=replay_failed 返回，让 Agent Workflow 保存完整证据。
    return {"ok": True, "data": result}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/report")
def user_report_portal():
    return FileResponse(STATIC_DIR / "report.html")


@app.get("/m2")
def m2_console():
    return FileResponse(STATIC_DIR / "m2.html")
