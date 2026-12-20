"""M5 结构化日志与请求/任务关联上下文。

只依赖标准库：
- JSON Lines 输出到控制台和可选文件；
- HTTP 入口生成或透传 X-Request-ID，并在响应头返回；
- worker 使用 job:{job_id} 作为异步链路 request_id；
- 日志不记录请求体、Authorization、Webhook 签名或数据库密码。

这不是 OpenTelemetry/Jaeger；它提供可按 request_id/refund_id/job_id 检索的本地关联日志。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, Request

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "m5_request_id", default=None
)
job_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "m5_job_id", default=None
)
refund_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "m5_refund_id", default=None
)
ticket_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "m5_ticket_id", default=None
)
run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "m5_run_id", default=None
)

_CONTEXT_VARS = {
    "request_id": request_id_var,
    "job_id": job_id_var,
    "refund_id": refund_id_var,
    "ticket_id": ticket_id_var,
    "run_id": run_id_var,
}
_EXTRA_FIELDS = {
    "service",
    "event",
    "method",
    "path",
    "status_code",
    "duration_ms",
    "worker_id",
    "dead_id",
    "job_type",
    "job_status",
    "attempt",
    "aggregate_id",
    "order_no",
    "error_code",
    "channel_status",
}
_LOGGING_CONFIGURED = False


def generate_request_id(prefix: str = "req") -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S%f')}-{uuid.uuid4().hex[:12]}"


def normalize_request_id(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if REQUEST_ID_PATTERN.fullmatch(value):
        return value
    return None


def get_request_id() -> str | None:
    return request_id_var.get()


def tracing_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    request_id = get_request_id()
    if request_id and REQUEST_ID_PATTERN.fullmatch(request_id):
        headers[REQUEST_ID_HEADER] = request_id
    return headers


def current_trace_context() -> dict[str, str]:
    """返回可随异步任务持久化的白名单上下文，不包含请求体或业务敏感字段。"""
    context: dict[str, str] = {}
    for name, variable in _CONTEXT_VARS.items():
        value = variable.get()
        if value is None:
            continue
        value = str(value)
        if name == "request_id" and normalize_request_id(value) is None:
            continue
        context[name] = value
    return context


@contextmanager
def trace_context(
    *,
    request_id: str | None = None,
    job_id: str | None = None,
    refund_id: str | None = None,
    ticket_id: str | None = None,
    run_id: str | None = None,
) -> Iterator[None]:
    tokens = []
    values = {
        "request_id": request_id,
        "job_id": job_id,
        "refund_id": refund_id,
        "ticket_id": ticket_id,
        "run_id": run_id,
    }
    try:
        for name, value in values.items():
            if value is not None:
                tokens.append((_CONTEXT_VARS[name], _CONTEXT_VARS[name].set(str(value))))
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


class JsonLineFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": getattr(record, "service", self.service),
            "message": record.getMessage(),
        }

        for field, variable in _CONTEXT_VARS.items():
            # logger.info(extra={"refund_id": ...}) 的单条字段优先于 contextvar。
            value = getattr(record, field, None) or variable.get()
            if value is not None:
                payload[field] = value

        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(service: str = "api-portal") -> None:
    """配置根 logger；重复调用不会叠加文件 handler。"""
    global _LOGGING_CONFIGURED

    log_level = os.getenv("M5_LOG_LEVEL", "INFO").upper()
    log_file = os.getenv("M5_LOG_FILE")
    root = logging.getLogger()
    root.setLevel(log_level)

    if _LOGGING_CONFIGURED:
        return

    formatter = JsonLineFormatter(service)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(_context_filter)
    root.addHandler(stream_handler)

    if log_file:
        path = Path(log_file)
        if not path.is_absolute():
            from .config import ROOT_DIR

            path = ROOT_DIR / path
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(_context_filter)
        root.addHandler(file_handler)

    # 不把数据库驱动的 DEBUG 连接包全部打出；业务 INFO/WARNING 仍保留。
    logging.getLogger("pymysql").setLevel(logging.WARNING)
    _LOGGING_CONFIGURED = True


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        for field, variable in _CONTEXT_VARS.items():
            if not hasattr(record, field):
                setattr(record, field, variable.get())
        return True


_context_filter = _ContextFilter()


def instrument_app(app: FastAPI, *, service: str = "api-portal") -> None:
    logger = logging.getLogger(f"{service}.http")

    @app.middleware("http")
    async def request_trace_middleware(request: Request, call_next):
        incoming = normalize_request_id(request.headers.get(REQUEST_ID_HEADER))
        request_id = incoming or generate_request_id()
        token = request_id_var.set(request_id)
        started = datetime.now()

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (datetime.now() - started).total_seconds() * 1000
            path_params = request.scope.get("path_params", {})
            logger.exception(
                "http_request_failed",
                extra={
                    "service": service,
                    "event": "http_request_failed",
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round(duration_ms, 2),
                    "refund_id": path_params.get("refund_id"),
                    "ticket_id": path_params.get("ticket_id"),
                    "run_id": path_params.get("run_id"),
                    "order_no": path_params.get("order_no"),
                },
            )
            request_id_var.reset(token)
            raise

        duration_ms = (datetime.now() - started).total_seconds() * 1000
        response.headers[REQUEST_ID_HEADER] = request_id
        path_params = request.scope.get("path_params", {})
        logger.info(
            "http_request",
            extra={
                "service": service,
                "event": "http_request",
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round(duration_ms, 2),
                "refund_id": path_params.get("refund_id"),
                "ticket_id": path_params.get("ticket_id"),
                "run_id": path_params.get("run_id"),
                "order_no": path_params.get("order_no"),
            },
        )
        request_id_var.reset(token)
        return response
