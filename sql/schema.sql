-- API 接入门户 M1 + M1.5 表结构。
-- 数据库由 init_db.py 或 MySQL 容器的 MYSQL_DATABASE 环境变量创建。

CREATE TABLE IF NOT EXISTS request_failures (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    request_id CHAR(32) NOT NULL COMMENT '后端生成的一次失败请求编号',
    method VARCHAR(10) NOT NULL,
    route VARCHAR(255) NOT NULL,
    status_code INT NOT NULL,
    error_code VARCHAR(64) NOT NULL,
    error_summary VARCHAR(1000) NOT NULL,
    field_errors JSON NOT NULL COMMENT '只保留字段位置、错误类型和安全描述',
    observed_fields JSON NOT NULL COMMENT '请求中实际出现且允许记录的字段名',
    missing_fields JSON NOT NULL COMMENT '缺少的必填字段名',
    business_context JSON NULL COMMENT '白名单内的业务快照，如订单号、金额、当时可退金额',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_request_failures_request_id (request_id),
    KEY idx_request_failures_route_created (route, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id VARCHAR(40) NOT NULL,
    request_id CHAR(32) NULL,
    ticket_kind VARCHAR(32) NOT NULL DEFAULT 'reported_failure'
        COMMENT 'reported_failure=失败记录建单，user_report=主动报障',
    submission_key VARCHAR(80) NULL COMMENT '同一次主动报障的客户端幂等键',
    order_no VARCHAR(40) NULL,
    refund_id VARCHAR(40) NULL,
    idempotency_key VARCHAR(80) NULL,
    description TEXT NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'submitted'
        COMMENT 'submitted/investigating/pending_user_verification/resolved',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (ticket_id),
    UNIQUE KEY uk_tickets_request_id (request_id),
    UNIQUE KEY uk_tickets_submission_key (submission_key),
    KEY idx_tickets_status_created (status, created_at),
    KEY idx_tickets_order_no (order_no),
    KEY idx_tickets_refund_id (refund_id),
    CONSTRAINT fk_tickets_request_failure
        FOREIGN KEY (request_id) REFERENCES request_failures (request_id),
    CONSTRAINT chk_tickets_status
        CHECK (status IN (
            'submitted',
            'investigating',
            'pending_user_verification',
            'resolved'
        ))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ticket_evidence_links (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ticket_id VARCHAR(40) NOT NULL,
    evidence_type VARCHAR(32) NOT NULL,
    evidence_ref VARCHAR(128) NOT NULL,
    source VARCHAR(32) NOT NULL DEFAULT 'user_provided',
    discovered_by VARCHAR(32) NOT NULL DEFAULT 'system',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_ticket_evidence_ref (ticket_id, evidence_type, evidence_ref),
    KEY idx_evidence_type_ref (evidence_type, evidence_ref),
    CONSTRAINT fk_ticket_evidence_ticket
        FOREIGN KEY (ticket_id) REFERENCES tickets(ticket_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS sandbox_orders (
    order_no VARCHAR(40) NOT NULL COMMENT '合成测试订单号',
    status VARCHAR(32) NOT NULL COMMENT 'paid/partially_refunded/refunded/closed',
    total_amount_minor BIGINT NOT NULL COMMENT '订单总额，单位：分',
    refunded_amount_minor BIGINT NOT NULL DEFAULT 0 COMMENT '累计退款金额，单位：分',
    currency CHAR(3) NOT NULL DEFAULT 'CNY',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (order_no),
    KEY idx_sandbox_orders_status (status),
    CONSTRAINT chk_sandbox_order_amount_range
        CHECK (refunded_amount_minor >= 0 AND refunded_amount_minor <= total_amount_minor),
    CONSTRAINT chk_sandbox_order_total_positive
        CHECK (total_amount_minor > 0),
    CONSTRAINT chk_sandbox_order_status_consistency
        CHECK (
            status = 'closed'
            OR (
                status = 'paid' AND refunded_amount_minor = 0
            )
            OR (
                status = 'partially_refunded'
                AND refunded_amount_minor > 0
                AND refunded_amount_minor < total_amount_minor
            )
            OR (
                status = 'refunded'
                AND refunded_amount_minor = total_amount_minor
            )
        )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS refund_requests (
    refund_id VARCHAR(40) NOT NULL COMMENT '退款单 ID',
    order_no VARCHAR(40) NOT NULL,
    idempotency_key VARCHAR(80) NOT NULL COMMENT '调用方提供的退款幂等键，仅成功退款持久化',
    request_hash CHAR(64) NOT NULL COMMENT '规范化退款参数 SHA-256，用于识别同键不同报文',
    amount_minor BIGINT NOT NULL COMMENT '本次退款金额，单位：分',
    currency CHAR(3) NOT NULL DEFAULT 'CNY',
    status VARCHAR(32) NOT NULL DEFAULT 'succeeded',
    source_request_id CHAR(32) NULL COMMENT '若由某次失败证据修正后重试，可关联原 request_id',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (refund_id),
    UNIQUE KEY uk_refund_requests_idempotency_key (idempotency_key),
    KEY idx_refund_requests_order_created (order_no, created_at, refund_id),
    CONSTRAINT fk_refund_requests_order
        FOREIGN KEY (order_no) REFERENCES sandbox_orders (order_no),
    CONSTRAINT chk_refund_amount_positive
        CHECK (amount_minor > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ticket_agent_runs (
    run_id VARCHAR(40) NOT NULL COMMENT 'Support Agent 生成的稳定诊断/复测运行 ID',
    ticket_id VARCHAR(40) NOT NULL,
    request_id CHAR(32) NULL,
    task_id VARCHAR(64) NULL COMMENT 'Support Agent 的排障会话 ID；门户不维护其 Checkpoint',
    status VARCHAR(32) NOT NULL
        COMMENT 'running/replay_passed/replay_failed/blocked/failed',
    diagnosis TEXT NULL,
    error_code VARCHAR(64) NULL,
    action VARCHAR(64) NULL COMMENT 'isolated_replay/query_only/blocked/manual_required',
    replay_case VARCHAR(64) NULL,
    replay_request JSON NULL,
    replay_response JSON NULL,
    assertions JSON NULL,
    error_message TEXT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (run_id),
    KEY idx_agent_runs_ticket_created (ticket_id, created_at, run_id),
    KEY idx_agent_runs_request (request_id),
    CONSTRAINT fk_agent_runs_ticket
        FOREIGN KEY (ticket_id) REFERENCES tickets (ticket_id),
    CONSTRAINT fk_agent_runs_request_failure
        FOREIGN KEY (request_id) REFERENCES request_failures (request_id),
    CONSTRAINT chk_agent_run_status
        CHECK (status IN (
            'running',
            'replay_passed',
            'replay_failed',
            'blocked',
            'failed'
        ))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
