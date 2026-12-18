-- M1.5 退款沙箱迁移脚本。
-- 对已有 api_portal 库执行；scripts/migrate_m1_5.py 会先判断 business_context 是否已存在，
-- 因此本文件中的 ALTER 不需要手工删除。

ALTER TABLE request_failures
    ADD COLUMN business_context JSON NULL
    COMMENT '白名单内的业务快照，如订单号、金额、当时可退金额'
    AFTER missing_fields;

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
