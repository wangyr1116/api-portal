-- M3：支持接入方主动报障、可空失败证据、报障幂等和后续证据关联。

ALTER TABLE tickets
    MODIFY COLUMN request_id CHAR(32) NULL COMMENT '关联失败请求；主动报障工单可为空';

ALTER TABLE tickets
    ADD COLUMN ticket_kind VARCHAR(32) NOT NULL DEFAULT 'reported_failure'
        COMMENT 'reported_failure=失败记录建单，user_report=接入方主动报障' AFTER request_id;

ALTER TABLE tickets
    ADD COLUMN submission_key VARCHAR(80) NULL
        COMMENT '接入方为同一次主动报障生成的幂等键' AFTER ticket_kind;

ALTER TABLE tickets
    ADD COLUMN order_no VARCHAR(40) NULL COMMENT '用户提供或证据中提取的订单号' AFTER submission_key;

ALTER TABLE tickets
    ADD COLUMN refund_id VARCHAR(40) NULL COMMENT '用户提供的退款单号' AFTER order_no;

ALTER TABLE tickets
    ADD COLUMN idempotency_key VARCHAR(80) NULL COMMENT '用户提供或证据中提取的幂等键' AFTER refund_id;

ALTER TABLE tickets
    ADD UNIQUE KEY uk_tickets_submission_key (submission_key);

ALTER TABLE tickets
    ADD KEY idx_tickets_order_no (order_no);

ALTER TABLE tickets
    ADD KEY idx_tickets_refund_id (refund_id);

UPDATE tickets SET ticket_kind = 'reported_failure' WHERE ticket_kind = 'failure';
UPDATE tickets SET ticket_kind = 'user_report' WHERE ticket_kind = 'fuzzy';

ALTER TABLE ticket_agent_runs
    MODIFY COLUMN request_id CHAR(32) NULL COMMENT '主动报障证据不足时可为空';

CREATE TABLE IF NOT EXISTS ticket_evidence_links (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ticket_id VARCHAR(40) NOT NULL,
    evidence_type VARCHAR(32) NOT NULL
        COMMENT 'request_failure/refund/order/idempotency_key',
    evidence_ref VARCHAR(128) NOT NULL COMMENT '请求号、退款号、订单号或幂等键',
    source VARCHAR(32) NOT NULL DEFAULT 'user_provided'
        COMMENT 'initial_failure/user_provided/discovered/controlled_replay',
    discovered_by VARCHAR(32) NOT NULL DEFAULT 'system'
        COMMENT 'portal/workflow/agent/evaluation',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_ticket_evidence_ref (ticket_id, evidence_type, evidence_ref),
    KEY idx_evidence_type_ref (evidence_type, evidence_ref),
    CONSTRAINT fk_ticket_evidence_ticket
        FOREIGN KEY (ticket_id) REFERENCES tickets(ticket_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='工单与后续调查发现的多条业务证据关联';
