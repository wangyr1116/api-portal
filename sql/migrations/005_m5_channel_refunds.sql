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
