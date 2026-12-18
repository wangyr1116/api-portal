"""Support Agent 可调用的受控沙箱复测用例。

Agent/LLM 不能通过这里传入任意金额、URL 或 SQL。每个 case 的测试订单、
幂等键和断言都由门户根据已保存证据与 run_id 确定性生成。
"""

from __future__ import annotations

import hashlib
from contextlib import closing
from typing import Any

from .db import connect, get_request_failure
from .agent_runs import get_run
from .refunds import (
    RefundError,
    canonical_request_hash,
    create_refund,
    get_order,
    get_refund_by_idempotency_key,
    list_order_refunds,
)


class ReplayCaseNotFound(LookupError):
    pass


class ReplayCaseConflict(ValueError):
    pass


def _suffix(run_id: str) -> str:
    return hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]


def _assertion(name: str, passed: bool, expected: Any, actual: Any) -> dict[str, Any]:
    return {
        "name": name,
        "passed": bool(passed),
        "expected": expected,
        "actual": actual,
    }


def _seed_partial_order(
    *,
    run_id: str,
    total_amount_minor: int,
    refunded_amount_minor: int,
    currency: str,
) -> str:
    """为一次 Agent run 创建独立合成订单和历史退款单。重复执行不重复造数据。"""
    suffix = _suffix(run_id)
    order_no = f"M2A{suffix}"
    seed_refund_id = f"RSEED{suffix}"
    seed_key = f"m2-seed-{suffix}"

    if refunded_amount_minor <= 0:
        status = "paid"
    elif refunded_amount_minor >= total_amount_minor:
        status = "refunded"
    else:
        status = "partially_refunded"

    request_hash = canonical_request_hash(
        order_no=order_no,
        amount_minor=refunded_amount_minor,
        currency=currency,
    )

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT IGNORE INTO sandbox_orders (
                    order_no, status, total_amount_minor,
                    refunded_amount_minor, currency
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    order_no,
                    status,
                    total_amount_minor,
                    refunded_amount_minor,
                    currency,
                ),
            )
            if refunded_amount_minor > 0:
                cursor.execute(
                    """
                    INSERT IGNORE INTO refund_requests (
                        refund_id, order_no, idempotency_key, request_hash,
                        amount_minor, currency, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'succeeded')
                    """,
                    (
                        seed_refund_id,
                        order_no,
                        seed_key,
                        request_hash,
                        refunded_amount_minor,
                        currency,
                    ),
                )
        connection.commit()

    return order_no


def _amount_exceeded_case(failure: dict[str, Any], run_id: str) -> dict[str, Any]:
    context = failure.get("business_context") or {}
    if failure.get("error_code") != "REFUND_AMOUNT_EXCEEDED":
        return {
            "status": "blocked",
            "action": "blocked",
            "message": "该用例只处理 REFUND_AMOUNT_EXCEEDED。",
            "assertions": [],
        }

    try:
        total = int(context["total_amount_minor"])
        already_refunded = int(context["refunded_amount_minor"])
        allowed = int(context["allowed_refundable_amount_minor"])
        requested = int(context["requested_amount_minor"])
        currency = str(context.get("currency") or "CNY")
    except (KeyError, TypeError, ValueError):
        return {
            "status": "blocked",
            "action": "blocked",
            "message": "失败证据缺少可信金额快照，禁止 Agent 自行补造金额。",
            "assertions": [],
        }

    if allowed <= 0 or requested <= allowed:
        return {
            "status": "blocked",
            "action": "blocked",
            "message": "当前证据不满足超额后按可退金额修正的条件。",
            "assertions": [],
        }

    original_order_no = str(context.get("order_no") or "")
    test_order_no = _seed_partial_order(
        run_id=run_id,
        total_amount_minor=total,
        refunded_amount_minor=already_refunded,
        currency=currency,
    )
    idempotency_key = f"m2-fix-{_suffix(run_id)}"
    request_body = {
        "order_no": test_order_no,
        "amount_minor": allowed,
        "currency": currency,
    }

    try:
        refund, created = create_refund(
            order_no=test_order_no,
            amount_minor=allowed,
            currency=currency,
            idempotency_key=idempotency_key,
        )
        domain_error = None
    except RefundError as exc:
        refund = None
        created = False
        domain_error = {
            "error_code": exc.error_code,
            "message": exc.message,
            "context": exc.context,
        }

    order = get_order(test_order_no)
    after_refunds = list_order_refunds(test_order_no) if order else []
    actual_refunded = int(order["refunded_amount_minor"]) if order else None
    actual_status = order["status"] if order else None

    assertions = [
        _assertion("使用独立测试订单", test_order_no != original_order_no,
                   "不同于原工单订单", test_order_no),
        _assertion("修正金额来自服务端证据", allowed == total - already_refunded,
                   total - already_refunded, allowed),
        _assertion("退款领域调用成功", refund is not None and domain_error is None,
                   "success", domain_error or refund),
        _assertion("累计退款等于订单总额", actual_refunded == total,
                   total, actual_refunded),
        _assertion("订单状态为全额退款", actual_status == "refunded",
                   "refunded", actual_status),
        _assertion("本次复测幂等键仅对应一笔退款",
                   sum(item["idempotency_key"] == idempotency_key for item in after_refunds) == 1,
                   1, sum(item["idempotency_key"] == idempotency_key for item in after_refunds)),
    ]
    passed = all(item["passed"] for item in assertions)

    return {
        "status": "replay_passed" if passed else "replay_failed",
        "action": "isolated_corrected_refund",
        "message": "已在隔离测试订单上按服务端计算的可退金额完成复测。" if passed
        else "隔离复测未满足全部业务断言。",
        "replay_request": {
            "method": "POST",
            "path": "/api/sandbox/refunds",
            "headers": {"Idempotency-Key": idempotency_key},
            "body": request_body,
            "source_request_id": failure["request_id"],
        },
        "replay_response": {
            "created": created,
            "refund": refund,
            "error": domain_error,
            "order_after": order,
        },
        "assertions": assertions,
    }


def _unknown_result_case(failure: dict[str, Any], run_id: str) -> dict[str, Any]:
    context = failure.get("business_context") or {}
    key = context.get("idempotency_key")
    if not key:
        return {
            "status": "blocked",
            "action": "blocked",
            "message": "结果不确定场景缺少幂等键，不能安全重放。",
            "assertions": [],
        }

    existing = get_refund_by_idempotency_key(str(key))
    if existing is None:
        return {
            "status": "blocked",
            "action": "query_first_or_manual",
            "message": "未查到已提交退款；禁止更换新幂等键发起第二笔退款，需人工确认。",
            "replay_request": {"idempotency_key": key},
            "assertions": [
                _assertion("已存在可重放的原退款", False, "refund record", None)
            ],
        }

    if (
        context.get("order_no") != existing["order_no"]
        or context.get("requested_amount_minor") != existing["amount_minor"]
        or context.get("currency") != existing["currency"]
        or (context.get("existing_refund_id") is not None
            and context["existing_refund_id"] != existing["refund_id"])
    ):
        return {
            "status": "blocked",
            "action": "blocked",
            "message": "失败证据与原退款参数不一致，禁止重放。",
            "assertions": [],
        }

    before_refunds = list_order_refunds(existing["order_no"])
    try:
        replayed, created = create_refund(
            order_no=existing["order_no"],
            amount_minor=int(existing["amount_minor"]),
            currency=existing["currency"],
            idempotency_key=existing["idempotency_key"],
        )
        error = None
    except RefundError as exc:
        replayed = None
        created = False
        error = {"error_code": exc.error_code, "message": exc.message}

    after_refunds = list_order_refunds(existing["order_no"])
    assertions = [
        _assertion("重放未新建退款单", created is False, False, created),
        _assertion("返回原 refund_id", replayed and replayed["refund_id"] == existing["refund_id"],
                   existing["refund_id"], replayed and replayed.get("refund_id")),
        _assertion("退款记录数量不变", len(after_refunds) == len(before_refunds),
                   len(before_refunds), len(after_refunds)),
        _assertion("重放领域调用成功", error is None, "success", error),
    ]
    passed = all(item["passed"] for item in assertions)
    return {
        "status": "replay_passed" if passed else "replay_failed",
        "action": "replay_original_idempotent_request",
        "message": "使用原幂等键和原参数重放，未产生重复退款。" if passed else "幂等重放断言失败。",
        "replay_request": {
            "method": "POST",
            "path": "/api/sandbox/refunds",
            "headers": {"Idempotency-Key": existing["idempotency_key"]},
            "body": {
                "order_no": existing["order_no"],
                "amount_minor": existing["amount_minor"],
                "currency": existing["currency"],
            },
            "source_request_id": failure["request_id"],
        },
        "replay_response": {"created": created, "refund": replayed, "error": error},
        "assertions": assertions,
    }


def _idempotency_conflict_case(failure: dict[str, Any], run_id: str) -> dict[str, Any]:
    context = failure.get("business_context") or {}
    key = context.get("idempotency_key")
    existing = get_refund_by_idempotency_key(str(key)) if key else None
    return {
        "status": "blocked",
        "action": "blocked",
        "message": (
            "相同幂等键对应不同参数；只能查询原退款并由人工确认，"
            "不能换新键绕过冲突。"
        ),
        "replay_request": None,
        "replay_response": {"existing_refund": existing, "conflict_context": context},
        "assertions": [
            _assertion("未执行新的退款写请求", True, "no create_refund call", True)
        ],
    }


def execute_replay_case(*, case_type: str, request_id: str, run_id: str) -> dict[str, Any]:
    failure = get_request_failure(request_id)
    if failure is None:
        raise ReplayCaseNotFound(request_id)
    run = get_run(run_id)
    if run is None:
        raise ReplayCaseNotFound(run_id)
    if run["request_id"] != request_id:
        raise ReplayCaseConflict("执行记录与失败证据不匹配。")
    expected_error = {
        "amount_exceeded_corrected": "REFUND_AMOUNT_EXCEEDED",
        "unknown_result_replay": "REFUND_RESULT_UNKNOWN",
        "idempotency_conflict_query": "IDEMPOTENCY_KEY_CONFLICT",
    }.get(case_type)
    if (expected_error is None or failure.get("error_code") != expected_error
            or failure.get("route") != "/api/sandbox/refunds"):
        raise ReplayCaseConflict("复测用例与失败类型不匹配。")
    if run["status"] != "running":
        raise ReplayCaseConflict("执行记录已结束，请查看已保存结果。")

    if case_type == "amount_exceeded_corrected":
        result = _amount_exceeded_case(failure, run_id)
    elif case_type == "unknown_result_replay":
        result = _unknown_result_case(failure, run_id)
    elif case_type == "idempotency_conflict_query":
        result = _idempotency_conflict_case(failure, run_id)
    else:
        result = {
            "status": "blocked",
            "action": "unsupported_case",
            "message": f"未配置的复测用例：{case_type}",
            "assertions": [],
        }

    result["case_type"] = case_type
    result["request_id"] = request_id
    result["run_id"] = run_id
    return result
