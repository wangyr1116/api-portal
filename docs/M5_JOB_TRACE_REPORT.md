# M5 异步任务 Trace 持久化验收报告

> 日期：2026-12-20  
> 范围：API Portal MySQL Outbox / Worker / 死信任务。  
> 结论：异步任务 Trace 专项 **7/7 通过**；任务队列 **7/7**、异步退款 **8/8**、Portal 既有测试 **18 tests OK**。

## 1. 对应招聘 JD

本项对应 M5 JD 调研中的：

- **J09 Python 后端实习生**：MySQL 事务、日志排查、消息队列/异步任务加分。
- **J10 Back-end Python Intern**：后台任务、日志指标、支付/OMS 集成。
- **J21 跨境支付后端**：Outbox/Saga、超时兜底、MQ 死信、消费幂等。
- **J22 电商支付后端**：MQ 异步任务、补偿、日志监控和回归测试。
- **J23 支付体系后端**：支付状态机、最终一致性、对账补偿和全链路日志。

## 2. 解决的具体业务问题

P1A 已实现退款提交、延迟查询和对账任务的 MySQL Outbox，但 worker 日志原先使用 `job:{job_id}` 作为 request_id。这样只能按单个任务 ID 查询，无法把下面的链路串成同一业务请求：

1. 用户创建退款，HTTP 请求生成 `X-Request-ID`；
2. 退款业务事务同时写入 `submit_refund` 任务；
3. worker 异步调用支付渠道，超时后生成 `query_refund` 延迟任务；
4. 查询仍未终态时继续重试，超过次数后进入死信；
5. 对账任务和人工排查需要从退款单回到原始请求、工单和任务日志。

本次把来源请求和业务关联 ID 随任务持久化，worker 执行时恢复上下文，使链式任务和死信记录仍能按同一 `request_id/refund_id/ticket_id` 检索。

## 3. 实现内容

### 3.1 数据结构

新增迁移：

- `sql/migrations/007_m5_job_trace_context.sql`
- `m5_jobs.trace_context_json`
- `m5_dead_letter_jobs.trace_context_json`

迁移通过 `information_schema.COLUMNS` 判断列是否存在，可重复执行；全新库的 `006_m5_job_outbox.sql` 也已直接包含该列。

持久化字段采用白名单：

```json
{
  "request_id": "原始 HTTP 或上游链路 ID",
  "refund_id": "退款单 ID",
  "ticket_id": "支持工单 ID",
  "run_id": "Agent 诊断运行 ID"
}
```

不保存请求体、Webhook 签名、数据库密码、渠道密钥或完整业务参数。`job_id` 不放入 trace 快照，因为它是任务自身标识，已由 `m5_jobs.job_id` 和日志中的 `job_id` 字段表达。

### 3.2 入队与消费

修改 `app/m5_jobs.py`：

- `enqueue_job()` 默认调用 `current_trace_context()` 捕获当前 contextvar；
- 支持内部显式传入 trace 字典，但外部 API 不允许任意注入业务关联字段；
- `_trace_json()` 只保留白名单字段，并校验 `request_id` 字符规则；
- `_row()` 将 `trace_context_json` 解析为 `trace_context`；
- `process_one()` 从任务快照恢复 `request_id/refund_id/ticket_id/run_id`，同时绑定当前 `job_id`；
- handler 内继续创建的延迟查询、对账等子任务会在 worker 上下文中自动继承同一来源请求；
- 任务进入死信时，trace 快照同步写入 `m5_dead_letter_jobs`。

修改 `app/observability.py`：

- 新增 `current_trace_context()`，导出当前可持久化的关联上下文。

## 4. 实际运行验证

### 4.1 专项验收

运行：

```powershell
cd D:\llm-learning\api-portal
.\.venv\Scripts\python.exe scripts\verify_m5_job_trace.py
```

结果：`data/m5_job_trace_smoke.json`，**7/7 通过**。

本次 trace：

```text
m5-job-trace-20261220154224
```

覆盖检查：

1. 非法 `request_id` 和非白名单 `job_id` 不会写入 trace 快照。
2. 入队时持久化 `request_id/ticket_id/refund_id`。
3. 父任务 worker 执行时恢复相同上下文。
4. handler 内创建的子任务在 Outbox 中继承同一 trace。
5. 子任务 worker 日志和 contextvar 仍为同一 `request_id`。
6. 永久失败任务进入死信后保留 trace 上下文。
7. JSONL 日志可按同一 `request_id` 关联两个成功任务和一个死信任务。

日志文件：

```text
data/m5_job_trace_smoke_20261220154224.jsonl
```

### 4.2 回归

任务队列：

```text
data/m5_job_trace_regression_queue.log
7/7 passed
```

异步退款：

```text
data/m5_job_trace_regression_async.log
8/8 passed
```

Portal 既有测试：

```text
Ran 18 tests in 2.898s

OK
```

日志：`data/m5_job_trace_regression_unittest.log`。

## 5. 验收后可增加的简历描述

> 为 MySQL Outbox 异步任务持久化 `request_id/refund_id/ticket_id` 上下文，worker 重试、链式延迟查询和死信归档均沿用同一链路 ID；结合 JSON 结构化日志，可还原“退款创建—异步提交—状态查询—补偿/死信”的完整执行路径。

当前仍不能写 OpenTelemetry、Jaeger、SkyWalking、ELK 或分布式 Trace 采样；本次是基于业务 ID、任务表和 JSONL 的轻量关联。

## 6. 面试追问预案

1. **为什么把 trace 存入任务表，而不是只打日志？**  
   日志用于检索，任务表快照用于 worker 跨进程、延迟重试和死信归档后恢复上下文；任务可能在数秒、数分钟或租约恢复后由另一个进程执行，contextvar 无法跨进程和延迟调度保留。

2. **为什么不直接存整个请求体？**  
   请求体可能包含敏感支付参数和用户信息，任务重试只需要业务 ID 与幂等键；完整业务状态应从退款表和事件表读取。

3. **子任务为什么能继承父请求？**  
   worker 执行父任务时通过 `trace_context()` 恢复来源请求，handler 内调用 `enqueue_job()` 会捕获当前 contextvar，因此延迟查询和对账任务自动继承同一 `request_id`。

4. **重试多次会不会生成多个 request_id？**  
   不会。`request_id` 表示来源业务请求，`job_id/attempts` 表示具体任务执行和尝试次数；一次来源请求可对应多个任务和多次尝试。

5. **死信为什么也要保留 trace？**  
   死信通常需要人工排查或重放。保留退款单、工单和来源请求后，可以直接检索最后一次失败错误、渠道状态和业务事件，避免死信成为无法定位的孤立消息。

6. **这和 OpenTelemetry 的 trace/span 有什么区别？**  
   当前实现是业务关联 ID 与结构化日志，不自动生成 span 树、耗时拓扑和跨服务采样。若接入 OTel，可把 `request_id` 映射为 trace ID，并为每次任务执行、HTTP 调用和重试创建子 span。

## 7. 尚未完成的边界

- 未接入 OpenTelemetry/Jaeger/ELK/Loki。
- 未实现死信人工重放 API；当前可查询死信和日志，重放仍需受控脚本或后续接口。
- 未把 Support Agent run 到 Portal 异步退款任务的完整跨库 trace 做端到端演练；目前 HTTP/MCP 同步链路与 Portal 内部异步任务分别已验收。
- 未引入 Redis、RabbitMQ、Kafka 或 Celery；当前结论仅适用于 MySQL Outbox/任务表。
