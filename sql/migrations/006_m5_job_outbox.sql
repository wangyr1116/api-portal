-- M5 P1A：事务性任务 Outbox / 可靠作业队列。
-- m5_jobs 同时承担“与业务数据同事务写入的待投递事件”和“worker 消费队列”，
-- 避免引入未实际运行的 MQ；job_key 保证同一业务动作不会因重试/补偿产生重复任务。

CREATE TABLE IF NOT EXISTS m5_jobs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    job_id VARCHAR(44) NOT NULL,
    job_key VARCHAR(160) NOT NULL COMMENT '业务幂等键，如 submit:{refund_id}',
    job_type VARCHAR(48) NOT NULL,
    aggregate_type VARCHAR(40) NOT NULL DEFAULT 'refund',
    aggregate_id VARCHAR(80) NOT NULL,
    payload_json JSON NOT NULL,
    trace_context_json JSON NULL COMMENT '入队时的 request_id/ticket_id/refund_id/run_id',
    status VARCHAR(24) NOT NULL DEFAULT 'pending'
        COMMENT 'pending/running/retry/succeeded/dead',
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 8,
    available_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    locked_by VARCHAR(80) NULL,
    locked_at DATETIME(6) NULL,
    last_error_code VARCHAR(80) NULL,
    last_error_message VARCHAR(2000) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    succeeded_at DATETIME(6) NULL,
    dead_at DATETIME(6) NULL,
    replay_count INT NOT NULL DEFAULT 0,
    last_replayed_at DATETIME(6) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_m5_jobs_job_id (job_id),
    UNIQUE KEY uk_m5_jobs_job_key (job_key),
    KEY idx_m5_jobs_claim (status, available_at, locked_at, id),
    KEY idx_m5_jobs_aggregate (aggregate_type, aggregate_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m5_dead_letter_jobs (
    dead_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    job_id VARCHAR(44) NOT NULL,
    job_key VARCHAR(160) NOT NULL,
    job_type VARCHAR(48) NOT NULL,
    aggregate_id VARCHAR(80) NOT NULL,
    payload_json JSON NOT NULL,
    trace_context_json JSON NULL,
    attempts INT NOT NULL,
    last_error_code VARCHAR(80) NULL,
    last_error_message VARCHAR(2000) NULL,
    dead_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (dead_id),
    UNIQUE KEY uk_m5_dead_job_id (job_id),
    KEY idx_m5_dead_type (job_type, dead_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
