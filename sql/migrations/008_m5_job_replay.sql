-- M5 P1A：死信人工重放次数与最后重放时间。可重复执行；全新库已在 006 中包含这些列。

SET @m5_replay_count_ddl = (
    SELECT IF(
        COUNT(*) = 0,
        'ALTER TABLE m5_jobs ADD COLUMN replay_count INT NOT NULL DEFAULT 0 AFTER dead_at',
        'SELECT 1'
    )
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'm5_jobs'
      AND COLUMN_NAME = 'replay_count'
);
PREPARE m5_replay_count_stmt FROM @m5_replay_count_ddl;
EXECUTE m5_replay_count_stmt;
DEALLOCATE PREPARE m5_replay_count_stmt;

SET @m5_last_replayed_ddl = (
    SELECT IF(
        COUNT(*) = 0,
        'ALTER TABLE m5_jobs ADD COLUMN last_replayed_at DATETIME(6) NULL AFTER replay_count',
        'SELECT 1'
    )
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'm5_jobs'
      AND COLUMN_NAME = 'last_replayed_at'
);
PREPARE m5_last_replayed_stmt FROM @m5_last_replayed_ddl;
EXECUTE m5_last_replayed_stmt;
DEALLOCATE PREPARE m5_last_replayed_stmt;
