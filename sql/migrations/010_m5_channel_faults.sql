CREATE TABLE IF NOT EXISTS m5_channel_faults (
    idempotency_key VARCHAR(100) PRIMARY KEY,
    outcome ENUM('success','failure','hold','reject') NOT NULL,
    response_mode ENUM('normal','504') NOT NULL,
    delay_ms INT UNSIGNED NOT NULL,
    expires_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
