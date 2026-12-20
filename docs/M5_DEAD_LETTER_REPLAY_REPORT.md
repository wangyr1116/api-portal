# M5 死信受控重放验收报告

更新时间：2026-12-20

## 1. 对应岗位 JD 要求

本功能对应支付交易、Python 后端和 AI 应用后端岗位中反复出现的要求：

- 异步任务、消息消费失败后的重试、死信处理与人工补偿。
- 支付退款状态机、幂等、并发更新、异常恢复和对账补偿。
- MySQL 事务、行锁、唯一键和任务状态流转。
- 线上问题排查所需的结构化日志、请求/任务 Trace 和操作审计。

JD 调研原文与编码见：

- `D:\llm-learning\support-agent-ticket-rules\docs\M5_JD_SKILL_MAPPING.md`
- 桌面副本：`C:\Users\User\Desktop\实习\M5_RAG升级_20261220\01_JD调研与技能映射.md`

## 2. 解决的业务问题

退款提交、渠道查询或对账补偿任务在多次退避重试后仍失败时，会进入死信表。真实运营场景不能直接丢弃这些任务，也不能允许重复点击“重放”造成并发退款或状态混乱。

本次实现提供受控人工重放闭环：

1. 死信记录继续保留，不删除原始错误、payload、trace 和失败次数。
2. 只有当前主任务状态为 `dead` 时才允许重放。
3. 重放时在同一事务内锁定死信和主任务，通过状态条件更新避免并发重复重置。
4. 重置任务为 `pending`，清空租约和最近错误，`attempts` 归零，同时累加 `replay_count`、记录 `last_replayed_at`。
5. 重放日志继续携带原 `request_id/refund_id/ticket_id/run_id`，并记录操作人参数。
6. 任务再次被消费时仍由退款状态机、任务 `job_key`、渠道退款号和渠道侧幂等保证安全；“重放”不等于“可以重复发起一笔新退款”。

## 3. 实现文件

- `sql/migrations/008_m5_job_replay.sql`：为旧库幂等补充 `replay_count`、`last_replayed_at`。
- `sql/migrations/006_m5_job_outbox.sql`：新库直接包含重放统计字段。
- `app/m5_jobs.py`：
  - `JobReplayConflict`
  - `replay_dead_letter(dead_id, operator="api")`
  - `POST /api/m5/jobs/dead-letters/{dead_id}/replay`
- `scripts/verify_m5_dead_letter_replay.py`：真实 MySQL + FastAPI TestClient 验收脚本。
- `data/m5_dead_letter_replay_smoke.json`：最近一次结构化验收结果。
- `data/m5_dead_letter_replay_20261220160143.jsonl`：本次重放结构化日志证据。

接口示例：

```http
POST /api/m5/jobs/dead-letters/13/replay?operator=verify-script
```

异常语义：

- 死信不存在：HTTP `404`，错误码 `DEAD_LETTER_NOT_FOUND`。
- 原任务不是 `dead` 或状态已被其他请求改变：HTTP `409`，错误码 `JOB_NOT_REPLAYABLE` / `JOB_REPLAY_CONFLICT`。

## 4. 实际运行验证

运行命令：

```powershell
cd D:\llm-learning\api-portal
.\.venv\Scripts\python.exe scripts\verify_m5_dead_letter_replay.py
```

最近一次结果：**7/7 PASS**。

| 验收项 | 结果 |
|---|---:|
| 永久失败任务进入死信 | PASS |
| 重放 API 将 dead 任务重置为 pending，attempts=0，replay_count=1，并保留 trace | PASS |
| 重置后重复重放返回 409 | PASS |
| 重放任务可被 worker 成功消费 | PASS |
| 原死信归档保留 | PASS |
| 不存在的 dead_id 返回 404 | PASS |
| 重放结构化日志包含 trace、dead_id 和 operator | PASS |

清理重复实现后执行的回归：

```powershell
.\.venv\Scripts\python.exe scripts\verify_m5_job_trace.py
.\.venv\Scripts\python.exe scripts\verify_m5_job_queue.py
.\.venv\Scripts\python.exe scripts\verify_m5_async_refunds.py

$env:DB_NAME='api_portal_test'
$env:DB_PORT='3307'
.\.venv\Scripts\python.exe -m unittest tests.test_refund_domain tests.test_refund_integration tests.test_m3_fuzzy_tickets
```

结果：

- 异步任务 Trace：**7/7 PASS**
- Outbox 任务队列：**7/7 PASS**
- 异步退款链路：**8/8 PASS**
- Portal 既有单元/集成测试：**18 tests OK**

## 5. 可写入简历的描述

可压缩为一条：

> 为退款异步任务实现退避重试、死信归档与受控人工重放接口，通过事务行锁和 `dead → pending` 条件更新防止并发重复操作，保留原始死信、重放次数和来源 Trace；7 项专项验收通过，退款异步、任务队列与 Trace 回归共 22 项脚本用例及 18 项既有测试通过。

注意：简历中不应写成“实现分布式消息队列”或“基于 Redis/RabbitMQ”。本机实际落地的是 MySQL Transactional Outbox/Job Queue。

## 6. 面试官可能追问

1. **为什么重置原任务，而不是插入一条新任务？**  
   当前方案保留同一 `job_id`、`job_key`、payload 和死信关联，便于沿同一业务动作追踪；`replay_count` 记录人工介入次数。若需要把每次重放作为独立消息审计，也可改为新建任务并增加 `replay_of_job_id`，两种模型各有取舍。

2. **重放时渠道实际上已经退款成功，但本地超时进入 unknown，怎么办？**  
   不能直接再次发起退款。提交 handler 会先读取本地退款单和渠道退款号，查询/恢复逻辑会向渠道核对；终态迁移在数据库行锁内更新预占和结算金额。

3. **两个运营同时点击重放如何避免竞争？**  
   事务内 `SELECT ... FOR UPDATE` 锁定死信和任务，并用 `UPDATE ... WHERE job_id=%s AND status='dead'` 的影响行数做 CAS 校验；第二个请求会得到 409。

4. **死信为什么不直接删除？**  
   死信保存最后错误、payload、尝试次数、trace 和死亡时间，用于资金异常排查、审计和后续补偿；重放后仍保留归档。

5. **当前实现离生产还有哪些差距？**  
   `operator` 目前只是查询参数，尚未接入登录鉴权、运营审批和操作审计表；还需要死信告警、权限控制、批量重放限流、重放频率限制和更完整的资金对账报表。

## 7. 未完成边界

本次没有接入 Redis、RabbitMQ、Kafka 或 Celery，也没有启动多实例调度器。原因是本机未安装并验证这些中间件；不能把未实际运行的组件写成已落地。当前 MySQL 队列适合本机和小规模实习项目演示，生产高吞吐场景仍需评估专用 MQ、分布式锁和调度平台。
