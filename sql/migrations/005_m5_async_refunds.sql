-- M5 P0C：异步退款、金额预占、Webhook 幂等与对账。
-- 仅用于隔离库 api_portal_m5；不修改 M1-M4 既有退款表语义。

CREATE TABLE IF NOT EXISTS m5_wallet_orders (
    order_no VARCHAR(40) NOT NULL,
    total_amount_minor BIGINT NOT NULL,
    reserved_amount_minor BIGINT NOT NULL DEFAULT 0 COMMENT '处理中退款预占金额',
    settled_amount_minor BIGINT NOT NULL DEFAULT 0 COMMENT '已成功退款结算金额',
    currency CHAR(3) NOT NULL DEFAULT 'CNY',
    version BIGINT NOT NULL DEFAULT 0,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (order_no),
    CONSTRAINT chk_m5_order_amounts_nonnegative
        CHECK (reserved_amount_minor >= 0 AND settled_amount_minor >= 0),
    CONSTRAINT chk_m5_order_amounts_within_total
        CHECK (reserved_amount_minor + settled_amount_minor <= total_amount_minor),
    CONSTRAINT chk_m5_order_total_positive
        CHECK (total_amount_minor > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_refund_requests (
    refund_id VARCHAR(44) NOT NULL,
    order_no VARCHAR(40) NOT NULL,
    idempotency_key VARCHAR(100) NOT NULL,
    request_hash CHAR(64) NOT NULL,
    amount_minor BIGINT NOT NULL,
    currency CHAR(3) NOT NULL DEFAULT 'CNY',
    status VARCHAR(24) NOT NULL DEFAULT 'pending'
        COMMENT 'pending/processing/unknown/succeeded/failed',
    channel_refund_id VARCHAR(80) NULL,
    channel_scenario VARCHAR(40) NOT NULL DEFAULT 'accept',
    attempt_count INT NOT NULL DEFAULT 0,
    query_count INT NOT NULL DEFAULT 0,
    next_retry_at DATETIME(6) NULL,
    last_error_code VARCHAR(80) NULL,
    last_error_message VARCHAR(1000) NULL,
    channel_event_seq BIGINT NOT NULL DEFAULT 0,
    succeeded_at DATETIME(6) NULL,
    failed_at DATETIME(6) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (refund_id),
    UNIQUE KEY uk_m5_refund_idempotency_key (idempotency_key),
    KEY idx_m5_refund_order_created (order_no, created_at, refund_id),
    KEY idx_m5_refund_status_retry (status, next_retry_at, updated_at),
    KEY idx_m5_refund_channel (channel_refund_id),
    CONSTRAINT fk_m5_refund_order
        FOREIGN KEY (order_no) REFERENCES m5_wallet_orders(order_no),
    CONSTRAINT chk_m5_refund_amount_positive CHECK (amount_minor > 0),
    CONSTRAINT chk_m5_refund_status
        CHECK (status IN ('pending', 'processing', 'unknown', 'succeeded', 'failed'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_refund_attempts (
    attempt_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    refund_id VARCHAR(44) NOT NULL,
    direction VARCHAR(16) NOT NULL COMMENT 'submit/query/webhook/reconcile',
    http_status INT NULL,
    ok TINYINT(1) NOT NULL DEFAULT 0,
    request_json JSON NULL,
    response_json JSON NULL,
    error_code VARCHAR(80) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (attempt_id),
    KEY idx_m5_attempt_refund (refund_id, created_at),
    CONSTRAINT fk_m5_attempt_refund
        FOREIGN KEY (refund_id) REFERENCES m5_refund_requests(refund_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_refund_state_events (
    event_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    refund_id VARCHAR(44) NOT NULL,
    from_status VARCHAR(24) NULL,
    to_status VARCHAR(24) NOT NULL,
    reason VARCHAR(80) NOT NULL,
    source VARCHAR(24) NOT NULL COMMENT 'submit/query/webhook/reconcile/recovery',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (event_id),
    KEY idx_m5_state_refund (refund_id, event_id),
    CONSTRAINT fk_m5_state_refund
        FOREIGN KEY (refund_id) REFERENCES m5_refund_requests(refund_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_webhook_events (
    event_id VARCHAR(100) NOT NULL,
    refund_id VARCHAR(44) NOT NULL,
    event_type VARCHAR(40) NOT NULL,
    event_seq BIGINT NOT NULL,
    payload_hash CHAR(64) NOT NULL,
    signature_valid TINYINT(1) NOT NULL,
    process_status VARCHAR(24) NOT NULL DEFAULT 'received'
        COMMENT 'duplicate/applied/ignored_stale/ignored_terminal/failed',
    response_code INT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    processed_at DATETIME(6) NULL,
    PRIMARY KEY (event_id),
    KEY idx_m5_webhook_refund (refund_id, created_at),
    CONSTRAINT fk_m5_webhook_refund
        FOREIGN KEY (refund_id) REFERENCES m5_refund_requests(refund_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_reconciliation_runs (
    run_id VARCHAR(44) NOT NULL,
    status VARCHAR(24) NOT NULL,
    checked_count INT NOT NULL DEFAULT 0,
    succeeded_count INT NOT NULL DEFAULT 0,
    failed_count INT NOT NULL DEFAULT 0,
    unknown_count INT NOT NULL DEFAULT 0,
    conflict_count INT NOT NULL DEFAULT 0,
    detail_json JSON NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    finished_at DATETIME(6) NULL,
    PRIMARY KEY (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 模拟支付渠道侧记录；逻辑上属于独立支付平台，本地沙箱为简化放在同一 MySQL 实例。
CREATE TABLE IF NOT EXISTS m5_channel_refunds (
    channel_refund_id VARCHAR(80) NOT NULL,
    idempotency_key VARCHAR(100) NOT NULL,
    order_no VARCHAR(40) NOT NULL,
    amount_minor BIGINT NOT NULL,
    currency CHAR(3) NOT NULL,
    scenario VARCHAR(40) NOT NULL,
    status VARCHAR(24) NOT NULL,
    query_count INT NOT NULL DEFAULT 0,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (channel_refund_id),
    UNIQUE KEY uk_m5_channel_idempotency_key (idempotency_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
