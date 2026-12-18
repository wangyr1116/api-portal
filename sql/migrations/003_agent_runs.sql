-- M2：工单处理状态与 Agent 诊断/复测回填记录。
-- 旧库的 tickets.status 是普通 VARCHAR，先扩展注释；CHECK 约束由 app.db 幂等检查后添加，
-- 因为 MySQL 不支持 ADD CHECK IF NOT EXISTS。

ALTER TABLE tickets
    MODIFY COLUMN status VARCHAR(32) NOT NULL DEFAULT 'submitted'
    COMMENT 'submitted/investigating/pending_user_verification/resolved';

CREATE TABLE IF NOT EXISTS ticket_agent_runs (
    run_id VARCHAR(40) NOT NULL COMMENT 'Support Agent 生成的稳定诊断/复测运行 ID',
    ticket_id VARCHAR(40) NOT NULL,
    request_id CHAR(32) NOT NULL,
    task_id VARCHAR(64) NULL COMMENT 'Support Agent 的排障会话 ID',
    status VARCHAR(32) NOT NULL
        COMMENT 'running/replay_passed/replay_failed/blocked/failed',
    diagnosis TEXT NULL,
    error_code VARCHAR(64) NULL,
    action VARCHAR(64) NULL,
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
