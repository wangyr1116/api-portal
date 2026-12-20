# M5 P1A：退款异步任务 Outbox、重试退避与死信验收报告

> 日期：2026-12-20  
> 项目：`D:\llm-learning\api-portal`  
> 数据库：本机 MySQL `127.0.0.1:3307` / `api_portal_m5`  
> 结论：**P1A 数据库可靠任务队列核心链路已实现并通过 7/7 真实验收；P0C 退款链路 8/8、既有 18 个测试全部通过。**  
> 简历边界：当前只能写 **MySQL 事务性 Outbox / 任务表 / 租约消费 / 退避死信**；本机未实际运行 Redis、RabbitMQ、Kafka 或 Celery，不能写这些组件已落地。

---

## 1. 对应招聘 JD

依据 `M5_JD_SKILL_MAPPING.md` 的 25 条岗位编码：

- **J21 跨境支付 Python/Java 后端**：明确要求支付状态机、Webhook、接口幂等、Outbox/Saga、超时兜底、Redis 锁、MQ 死信和消费幂等。
- **J22 电商支付后端**：订单/退款/对账、MQ 异步任务、分布式事务/补偿、日志监控和回归测试。
- **J23 支付体系后端**：回调幂等防重、预扣/实扣/冲正、补偿、渠道/业务对账、MQ 最终一致性。
- **J25 直播钱包支付后台实习**：充值/提现/退款/对账、资金安全、MySQL/MQ/Redis 和一致性。
- **J09/J10/J11/J13**：Python 后端实习中反复出现 Redis、后台任务、Celery、RabbitMQ/Kafka/SQS、测试和日志排查。
- **J03/J12**：AI Agent 应用岗也要求任务编排、工具重试、错误处理、Redis/MySQL 和服务稳定性。

JD 报告中的原始判断是：Redis/缓存/分布式锁约 12/25，MQ/异步任务约 9/25；支付定向样本会显著放大这些要求，不能解释为全部实习市场占比。

---

## 2. 解决的具体业务问题

P0C 已支持退款创建、金额预占、超时 `unknown`、主动查询、Webhook 和对账，但“谁来持续查询 unknown 退款”仍缺少可靠任务层。

如果只在 API 请求线程里同步调用渠道：

1. 网关超时后请求线程结束，退款可能长期停在 `unknown/processing`；
2. 进程重启会丢失内存里的延迟查询任务；
3. 定时扫描和人工重试可能并发提交同一退款；
4. 瞬时渠道故障如果无限重试，会造成流量放大；
5. 超过最大尝试次数的任务需要隔离，不能阻塞正常队列；
6. 退款事务提交后再写内存队列，可能出现“退款已预占但任务丢失”。

因此新增与退款数据同事务提交的 `m5_jobs` 任务表，作为轻量 **Transactional Outbox + Job Queue**：

- 创建退款时，在同一个 MySQL 事务内写入 `submit:{refund_id}` 任务；
- worker 提交退款；若渠道返回处理中或超时未知，再幂等创建 `query:{refund_id}` 延迟查询任务；
- 查询仍未终态时按指数退避重试；
- 超过最大尝试次数进入 `dead`，并写入 `m5_dead_letter_jobs`；
- 多 worker 通过 `SELECT ... FOR UPDATE SKIP LOCKED` 并发领取；
- worker 崩溃后，租约过期任务可被其他 worker 接管；
- 重复消费由退款幂等键、渠道幂等键、状态机和唯一 `job_key` 共同保证安全。

这不是 Kafka/RabbitMQ，而是当前单机 MySQL 沙箱中可真实运行、可审查、可测试的最终一致性任务模型。

---

## 3. 新增/修改文件

| 文件 | 作用 |
|---|---|
| `sql/migrations/006_m5_job_outbox.sql` | `m5_jobs` 与 `m5_dead_letter_jobs` 表、唯一键和领取索引 |
| `app/m5_jobs.py` | 入队、领取、租约、完成、退避、死信、worker handler、HTTP 查询接口 |
| `app/m5_async_refunds.py` | 建退款同事务写入提交任务；M5 初始化自动加载 005/006 迁移 |
| `app/main.py` | 挂载 `/api/m5/jobs` 路由 |
| `scripts/verify_m5_job_queue.py` | P1A 真实 MySQL + 模拟渠道 + 并发/恢复/死信验收 |
| `scripts/run_m5_worker.py` | 独立 worker 入口，支持 `--once`、`--loop`、`--max-jobs` |
| `data/m5_job_queue_smoke.json` | 7/7 验收结果 |

### 3.1 关键表约束

`m5_jobs`：

- `job_id`：任务 ID 唯一；
- `job_key`：业务幂等键唯一，例如 `submit:{refund_id}`、`query:{refund_id}`；
- `status`：`pending / running / retry / succeeded / dead`；
- `attempts`、`max_attempts`：已尝试次数和上限；
- `available_at`：下次可领取时间，用于延迟查询和指数退避；
- `locked_by`、`locked_at`：worker 租约；
- `last_error_code/message`：最近失败原因。

`m5_dead_letter_jobs`：

- 保存超过最大重试次数的任务载荷、尝试次数和最后错误；
- `job_id` 唯一，避免死信重复归档。

---

## 4. 实际运行验证

### 4.1 P1A 验收命令

```powershell
cd D:\llm-learning\api-portal
$env:DB_NAME='api_portal_m5'
$env:DB_PORT='3307'
.\.venv\Scripts\python.exe scripts\verify_m5_job_queue.py
```

实际结果：

```text
PASS transactional_outbox_job_consumed
PASS retryable_unknown_chains_query_job
PASS duplicate_job_consumption_is_idempotent
PASS concurrent_claim_uses_row_lock_skip_locked
PASS expired_lease_is_reclaimed
PASS exponential_backoff_max_attempts_dead_letter
PASS rolled_back_business_transaction_has_no_job

passed: 7 / total: 7
```

证据文件：`data/m5_job_queue_smoke.json`。

### 4.2 七个验收点说明

1. **事务 Outbox 与消费成功**：创建退款和 `submit` 任务在同一事务；worker 消费后渠道明确失败，退款变 `failed`，预占金额释放。
2. **unknown 链式延迟查询**：首次提交超时进入 `unknown`，自动生成 `query` 任务；查询成功后退款 `succeeded`，订单结算金额增加。
3. **重复消费幂等**：同一提交任务被再次执行后，本地退款和模拟渠道退款仍各只有 1 笔。
4. **并发领取**：两个线程同时领取同一任务，只有一个 worker 成功，验证行锁与 `SKIP LOCKED`。
5. **租约恢复**：将运行中任务的 `locked_at` 回拨模拟崩溃和租约过期，新 worker 可重新领取，`attempts` 增加到 2。
6. **退避与死信**：最大尝试次数为 3 时，前两次退避延迟为 1s、2s，第三次进入 `dead` 并写入死信表。
7. **事务回滚反例**：超额退款被拒绝并回滚，不产生对应 Outbox 任务。

### 4.3 Worker 入口实跑

```powershell
.\.venv\Scripts\python.exe scripts\run_m5_worker.py --once --max-jobs 1
```

实际返回：

```python
{
  "worker_id": "worker-10332",
  "processed_count": 1,
  "jobs": [{
    "job_type": "query_refund",
    "status": "retry",
    "attempts": 2
  }]
}
```

该结果同时说明：渠道不可用时任务不会被直接标记成功，而是进入可追踪的重试状态。

### 4.4 回归验证

P0C 异步退款验收：

```text
M5 异步退款验收：8/8 通过
```

既有 API Portal 回归：

```powershell
$env:DB_NAME='api_portal_test'
.\.venv\Scripts\python.exe -m unittest `
  tests.test_refund_domain `
  tests.test_refund_integration `
  tests.test_m3_fuzzy_tickets
```

结果：

```text
Ran 18 tests in 2.432s

OK
```

---

## 5. 可增加的简历描述

只有在本报告和脚本均可复现时，才建议加入：

> 针对退款渠道超时与状态不一致问题，基于 MySQL 事务表实现 Outbox 异步任务、延迟查询、指数退避和死信补偿；通过唯一任务键、`FOR UPDATE SKIP LOCKED` 租约领取及退款幂等状态机，保证任务至少投递一次时退款提交、查询和结算不重复执行，并用 7 项故障注入验收覆盖超时恢复、重复消费、并发领取和重试上限。

如果版面紧张，可压缩为：

> 实现退款 Outbox 异步任务与补偿队列，支持延迟查询、指数退避、租约接管和死信归档；通过幂等键、行锁和状态机保证重复消费下资金状态一致，核心链路 7 项验收通过。

**不建议写：**

- “使用 Redis/RabbitMQ/Kafka/Celery”——本轮没有实际运行；
- “实现高可用消息队列”——当前是单 MySQL 实例上的轻量任务表；
- “通过 kill 进程验证崩溃恢复”——本轮是通过租约时间过期模拟接管，尚未做真实进程强杀和多实例演练；
- “线上高并发/高吞吐”——没有流量和性能压测数据。

---

## 6. 面试官可能追问

### Q1：为什么不用 Redis/MQ，而用 MySQL 任务表？

当前项目的核心约束是资金状态一致性和本机可验证性。退款单、预占金额、状态事件和任务需要在同一个本地事务中提交；MySQL 任务表可以直接承担 Outbox，避免“数据库提交成功但消息丢失”。Redis/MQ 更适合高吞吐、削峰和多消费者场景，但引入后还要处理消息可靠投递、消费幂等、死信和监控，不能只作为简历关键词。

### Q2：什么是 Outbox 模式？这里怎么体现？

业务数据和待执行任务先在同一个数据库事务中写入。创建退款时同时写 `m5_refund_requests`、金额预占、状态事件和 `m5_jobs`；事务回滚则任务也不存在。worker 再异步读取任务并调用外部渠道。它解决的是数据库事务和外部 HTTP/消息发送无法原子提交的问题。

### Q3：任务重复消费怎么办？

任务队列提供的是至少一次语义，worker 崩溃、租约过期或响应丢失都可能导致重复执行。消费安全不能只依赖“任务不重复”，还要依赖：

- `job_key` 唯一，避免同一业务动作产生多个任务；
- 退款 `idempotency_key` 唯一；
- 模拟渠道按同一幂等键返回原退款；
- 终态状态机和行锁阻止重复结算；
- Webhook 与主动查询共用终态迁移逻辑。

### Q4：指数退避和死信如何设计？

当前退避时间为 `base * 2^(attempts-1)`，并设置上限；业务明确失败不应无限重试，未知网络错误可重试。达到 `max_attempts` 后任务进入 `dead`，同时写入死信表，保留载荷、尝试次数和最后错误，供人工排查或后续管理端重放。生产中通常还会加随机抖动、错误分类、告警和死信重放接口。

### Q5：租约机制解决什么问题？

worker 领取任务后设置 `locked_by` 和 `locked_at`。如果 worker 在调用渠道后、完成任务前崩溃，任务会一直处于 `running`；租约过期后其他 worker 可以重新领取。因为退款提交和查询本身幂等，重复接管不会生成第二笔退款。

### Q6：`SKIP LOCKED` 的作用是什么？

多个 worker 并发执行 `SELECT ... FOR UPDATE` 时，没有 `SKIP LOCKED` 会等待其他事务释放行锁；`SKIP LOCKED` 让当前 worker 跳过已锁定任务，直接领取下一条，从而提高多消费者并发度。验收中两个并发领取只有一个成功。

### Q7：查询任务为什么要延迟，而不是立刻循环查询？

渠道处理需要时间，立刻高频查询会增加渠道压力且多数仍为处理中。首次提交超时后设置延迟查询；查询仍活跃时按退避策略再次调度。超过次数后保留 `unknown/processing` 并进入死信或对账，由对账批次和人工介入处理，而不是推断渠道失败。

### Q8：如果 worker 执行成功但完成状态更新失败怎么办？

任务会因未 `complete` 且租约过期被重新领取，属于至少一次投递。handler 必须幂等：提交接口使用同一退款幂等键，查询和结算使用行锁与终态条件更新，因此重复执行不会重复结算。这也是“至少一次 + 幂等消费”而不是追求难验证的“恰好一次”。

---

## 7. 当前差距与下一步

P1A 已覆盖任务队列核心语义，但仍未完成：

1. **真实调度进程常驻**：已有 `run_m5_worker.py --loop`，但尚未注册系统服务或容器；
2. **多进程/强杀演练**：当前用过期租约模拟崩溃，后续可启动两个 worker 并强杀其中一个；
3. **对账分布式锁**：多实例同时跑对账时可用 MySQL 咨询锁或 Redis 锁，当前尚未实现；
4. **Redis 明确用途**：本机没有 Redis 运行时；若后续接入，应优先用于对账锁、worker 并发协调或热点退款状态缓存，并提供 `PING`、锁竞争和释放证据；
5. **死信管理接口**：目前可通过 `/api/m5/jobs/dead-letters` 查询，尚未提供带权限控制的人工重放 API；
6. **可观测性**：任务状态迁移还未与 `request_id/refund_id/job_id` 结构化日志关联，属于 P1B/P2。

---

## 8. 一键复现材料

```text
代码：
  app/m5_jobs.py
  app/m5_async_refunds.py
  sql/migrations/006_m5_job_outbox.sql
  scripts/verify_m5_job_queue.py
  scripts/run_m5_worker.py

证据：
  data/m5_job_queue_smoke.json

回归：
  scripts/verify_m5_async_refunds.py  -> 8/8
  unittest 退款/集成/模糊工单          -> 18 tests OK
```
