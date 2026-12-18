"""把请求校验异常和业务异常转换为可安全入库的证据。

白名单原则：
- 只记录字段名、字段位置、错误类型、通用安全描述和明确开放的业务字段；
- 不保存完整原始请求体、邮箱明文、请求头、Cookie、Token 或 Pydantic 的 input/ctx；
- 退款金额等业务字段只在类型可信或由服务端从数据库计算时进入 business_context。
"""

from __future__ import annotations

import json
from typing import Any

# M1 注册接口允许记录的字段名。
REGISTRATION_ALLOWED_FIELDS = {"email", "email_address"}

# M1.5 退款接口允许从 JSON 中识别的字段名；幂等键来自请求头，单独按白名单处理。
REFUND_ALLOWED_FIELDS = {"order_no", "amount_minor", "currency"}

_SAFE_MESSAGE_BY_TYPE = {
    "missing": "必填字段缺失",
    "string_pattern_mismatch": "字段格式不符合要求",
    "value_error": "字段值不合法",
    "type_error": "字段类型不正确",
    "int_type": "必须是整数",
    "int_parsing": "必须是整数",
    "greater_than": "数值必须大于 0",
    "extra_forbidden": "存在不允许的字段",
}


def parse_request_fields(
    raw_body: bytes | str | None,
    allowed_fields: set[str] | None = None,
) -> list[str]:
    """只提取白名单字段名，不保留字段值。"""
    allowed = allowed_fields or REGISTRATION_ALLOWED_FIELDS
    if not raw_body:
        return []
    if isinstance(raw_body, bytes):
        raw_body = raw_body.decode("utf-8", errors="ignore")

    try:
        parsed = json.loads(raw_body)
    except (json.JSONDecodeError, TypeError):
        return []

    if not isinstance(parsed, dict):
        return []

    return [key for key in parsed.keys() if key in allowed]


def _field_name(error: dict[str, Any]) -> str:
    location = error.get("loc") or ()
    parts = [
        str(part).replace("-", "_")
        for part in location
        if str(part) not in {"body", "header", "query", "path"}
    ]
    return ".".join(parts) if parts else "body"


def _safe_field_errors(errors: list[dict[str, Any]]) -> list[dict[str, str]]:
    field_errors: list[dict[str, str]] = []
    for error in errors:
        error_type = str(error.get("type", "validation_error"))
        field = _field_name(error)
        # 不直接保存 error["msg"]/input/ctx，避免某些校验器把输入值带进上下文。
        safe_message = _SAFE_MESSAGE_BY_TYPE.get(error_type, "请求参数未通过校验")
        field_errors.append(
            {
                "field": field,
                "error_type": error_type,
                "message": safe_message,
            }
        )
    return field_errors


def build_validation_evidence(
    *,
    raw_body: bytes | str | None,
    errors: list[dict[str, Any]],
) -> dict[str, Any]:
    """M1 注册接口校验证据，保持原有返回结构。"""
    observed_fields = parse_request_fields(raw_body, REGISTRATION_ALLOWED_FIELDS)
    field_errors = _safe_field_errors(errors)
    missing_fields: list[str] = []

    for error in errors:
        field = _field_name(error)
        if error.get("type") == "missing" and field in REGISTRATION_ALLOWED_FIELDS:
            missing_fields.append(field)

    if "email" in missing_fields and "email_address" in observed_fields:
        error_code = "field_name_mismatch_or_missing"
        summary = "缺少必填字段 email；请求中实际出现了 email_address，可能是字段名不匹配。"
    elif "email" in missing_fields:
        error_code = "missing_required_field"
        summary = "缺少必填字段 email。"
    else:
        error_code = "invalid_field_value"
        summary = "注册请求字段校验未通过，请根据字段位置和错误类型修正。"

    return {
        "error_code": error_code,
        "error_summary": summary,
        "field_errors": field_errors,
        "observed_fields": observed_fields,
        "missing_fields": missing_fields,
        "business_context": None,
    }


def safe_refund_context(
    raw_body: bytes | str | None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """从退款 JSON 中提取类型可信的白名单业务字段。

    非法金额（浮点、布尔、字符串）不保存原值，避免把未通过类型校验的输入当成金额快照。
    """
    context: dict[str, Any] = {}
    if idempotency_key:
        context["idempotency_key"] = idempotency_key[:80]

    if not raw_body:
        return context
    if isinstance(raw_body, bytes):
        raw_body = raw_body.decode("utf-8", errors="ignore")
    try:
        parsed = json.loads(raw_body)
    except (json.JSONDecodeError, TypeError):
        return context
    if not isinstance(parsed, dict):
        return context

    order_no = parsed.get("order_no")
    if isinstance(order_no, str) and order_no.strip():
        context["order_no"] = order_no.strip()[:40]

    amount = parsed.get("amount_minor")
    # bool 是 int 的子类，必须显式排除；float 和数字字符串也不能作为整数金额入库。
    if isinstance(amount, int) and not isinstance(amount, bool):
        context["requested_amount_minor"] = amount

    currency = parsed.get("currency")
    if isinstance(currency, str) and currency.strip():
        context["currency"] = currency.strip()[:3]

    return context


def build_refund_validation_evidence(
    *,
    raw_body: bytes | str | None,
    errors: list[dict[str, Any]],
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """退款接口参数校验失败证据。"""
    observed_fields = parse_request_fields(raw_body, REFUND_ALLOWED_FIELDS)
    field_errors = _safe_field_errors(errors)
    missing_fields: list[str] = []
    error_fields = {item["field"] for item in field_errors}

    for error in errors:
        field = _field_name(error)
        if error.get("type") == "missing":
            missing_fields.append(field)

    if "idempotency_key" in error_fields or "idempotency-key" in error_fields:
        summary = "缺少有效的 Idempotency-Key 请求头。"
    elif "amount_minor" in error_fields:
        summary = "退款金额 amount_minor 必须是正整数，单位为分；不接受小数、布尔值或字符串。"
    elif "order_no" in missing_fields:
        summary = "缺少必填字段 order_no。"
    elif "currency" in error_fields:
        summary = "币种不合法，当前沙箱仅支持 CNY。"
    else:
        summary = "退款请求参数校验未通过，请根据字段位置和错误类型修正。"

    return {
        "error_code": "VALIDATION_ERROR",
        "error_summary": summary,
        "field_errors": field_errors,
        "observed_fields": observed_fields,
        "missing_fields": missing_fields,
        "business_context": safe_refund_context(
            raw_body, idempotency_key=idempotency_key
        ),
    }
