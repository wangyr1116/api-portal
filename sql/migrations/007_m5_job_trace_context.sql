-- M5 P1B：为已存在的 Outbox 任务库补充 trace 上下文列。
-- 使用 information_schema + 动态 DDL，使迁移可重复执行；全新库已在 006 中包含该列。

SET @m5_job_trace_ddl = (
    SELECT IF(
        COUNT(*) = 0,
        'ALTER TABLE m5_jobs ADD COLUMN trace_context_json JSON NULL COMMENT ''入队时的 request_id/ticket_id/refund_id/run_id'' AFTER payload_json',
        'SELECT 1'
    )
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'm5_jobs'
      AND COLUMN_NAME = 'trace_context_json'
);
PREPARE m5_job_trace_stmt FROM @m5_job_trace_ddl;
EXECUTE m5_job_trace_stmt;
DEALLOCATE PREPARE m5_job_trace_stmt;

SET @m5_dead_trace_ddl = (
    SELECT IF(
        COUNT(*) = 0,
        'ALTER TABLE m5_dead_letter_jobs ADD COLUMN trace_context_json JSON NULL AFTER payload_json',
        'SELECT 1'
    )
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'm5_dead_letter_jobs'
      AND COLUMN_NAME = 'trace_context_json'
);
PREPARE m5_dead_trace_stmt FROM @m5_dead_trace_ddl;
EXECUTE m5_dead_trace_stmt;
DEALLOCATE PREPARE m5_dead_trace_stmt;
