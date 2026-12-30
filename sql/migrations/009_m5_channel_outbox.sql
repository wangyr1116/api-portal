CREATE TABLE IF NOT EXISTS m5_channel_outbox (
    event_id VARCHAR(100) PRIMARY KEY,
    channel_refund_id VARCHAR(80) NOT NULL UNIQUE,
    refund_id VARCHAR(44) NOT NULL,
    event_type VARCHAR(32) NOT NULL,
    status ENUM('pending','sending','sent','dead') NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    available_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    last_error VARCHAR(255),
    sent_at DATETIME(6),
    KEY idx_delivery (status, available_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
