# M5 P1B：结构化日志与关联 ID 验收报告

> 日期：2026-12-20  
> 项目：`D:\llm-learning\api-portal`  
> 结论：**API Portal → 模拟支付渠道的 HTTP 链路、异步 worker 任务链路已实现 JSON 结构化日志和关联 ID，6/6 项验收通过；退款、任务队列和既有 18 个测试回归通过。**  
> 未完成边界：尚未接入 ELK/Loki/OpenTelemetry/Jaeger；尚未完成 Support/RAG 三服务全链路透传；Docker 当前不在 PATH，Compose 未做实际启动验收。

---

## 1. 对应招聘 JD

依据 `M5_JD_SKILL_MAPPING.md`：

- **J01/J02/J05**：AI Agent 与 Agentic AI 岗位要求 trace、错误处理、工具调用观察、延迟和故障回放。
- **J10**：Python 后端实习要求日志、指标、告警和支付/OMS 集成。
- **J22**：电商支付后端要求日志监控、单元/回归测试。
- **J23**：支付体系后端要求全链路日志、回调幂等、补偿和对账。
- **J24**：字节财经支付核心要求报警监控、容灾降级和可扩展系统设计。

JD 报告中“结构化日志/trace/跨服务排障”是 P1B/P2 方向；本阶段只实现本机可运行、可检索、可测试的轻量关联日志，不把未运行的重型可观测平台写成已落地。

---

## 2. 解决的具体问题

退款异步链路包含 API 请求、MySQL 事务、支付渠道 HTTP、Webhook、延迟查询任务、worker 重试和对账。出现“退款长时间 processing”时，如果只有普通文本日志，很难回答：

- 是哪一次用户请求触发的提交？
- 门户调用渠道时使用的 `X-Request-ID` 是什么？
- 哪个 job 在重试，第几次尝试，关联哪笔退款？
- Webhook、主动查询和 worker 是否处理同一笔退款？
- 日志中的外部输入是否伪造了换行或注入字段？
- 日志是否泄漏 Webhook secret、数据库密码或请求体中的敏感信息？

本次新增：

1. **JSON Lines 结构化日志**：时间、级别、logger、服务名、消息、请求方法、路径、状态码、耗时和业务 ID。
2. **HTTP `X-Request-ID`**：
   - 合法入站 ID 直接复用；
   - 缺失时生成 `req-时间戳-UUID`；
   - 非法 ID（空格、换行、超长等）不直接写入日志上下文，替换为新生成 ID；
   - 响应头返回同一 ID。
3. **路径业务 ID 提取**：从 `/api/m5/refunds/{refund_id}/submit` 等路径提取 `refund_id`，后续可扩展 `ticket_id/run_id/order_no`。
4. **跨 HTTP 服务透传**：门户调用模拟支付渠道时自动写入 `X-Request-ID`；渠道中间件记录同一 ID 和自己的服务名 `m5-mock-channel`。
5. **异步任务关联**：worker 使用 `job:{job_id}` 作为异步链路 request_id，并记录 `job_id/refund_id/worker_id/job_type/attempt/job_status/error_code`。
6. **日志检索脚本**：支持按 `request_id/refund_id/job_id/ticket_id/level` 过滤 JSONL。
7. **敏感信息边界**：中间件不记录请求体、Authorization、Webhook 签名或数据库密码；验收断言指定 secret 不出现在日志文件。

---

## 3. 新增/修改文件

| 文件 | 作用 |
|---|---|
| `app/observability.py` | JSON Formatter、contextvars、`X-Request-ID` 校验/生成、HTTP 中间件、出站请求头透传、worker 上下文管理器 |
| `app/main.py` | 初始化日志并给门户和模拟渠道 FastAPI 应用安装 trace 中间件 |
| `app/m5_async_refunds.py` | 调渠道提交/查询接口时透传 `X-Request-ID` |
| `app/m5_jobs.py` | worker 领取、成功、重试、死信日志及 `job_id/refund_id` 上下文 |
| `scripts/verify_m5_observability.py` | 真实 HTTP + 模拟渠道 + worker 的 6 项验收 |
| `scripts/search_m5_logs.py` | JSONL 关联 ID 检索 CLI |
| `data/m5_observability_smoke.json` | 验收汇总 |
| `data/m5_observability_smoke.jsonl` | 验收产生的结构化日志样例 |

---

## 4. 实际运行验证

### 4.1 验收命令

```powershell
cd D:\llm-learning\api-portal
$env:DB_NAME='api_portal_m5'
$env:DB_PORT='3307'
$env:M5_LOG_FILE='data/m5_observability_smoke.jsonl'
.\.venv\Scripts\python.exe scripts\verify_m5_observability.py
```

实际结果：

```text
PASS http_request_id_and_business_path_logged
PASS request_id_propagates_across_http_to_channel
PASS worker_logs_correlate_job_and_refund
PASS missing_request_id_is_generated_and_returned
PASS invalid_incoming_request_id_is_replaced
PASS secrets_are_not_written_to_log_file

passed: 6 / total: 6
```

证据：`data/m5_observability_smoke.json`。

### 4.2 同一 trace 的三条关键日志

以下为验收日志中的关联样例（已省略部分字段）：

```json
{
  "service": "api-portal",
  "event": "http_request",
  "request_id": "m5-obs-20261220151643",
  "method": "POST",
  "path": "/api/m5/refunds",
  "status_code": 200
}
{
  "service": "m5-mock-channel",
  "event": "http_request",
  "request_id": "m5-obs-20261220151643",
  "method": "POST",
  "path": "/m5-channel/refunds",
  "status_code": 202
}
{
  "service": "api-portal",
  "event": "http_request",
  "request_id": "m5-obs-20261220151643",
  "refund_id": "M5R202612201516436144027b753bd8",
  "method": "POST",
  "path": "/api/m5/refunds/M5R.../submit",
  "status_code": 200,
  "duration_ms": 16.82
}
```

worker 日志：

```json
{
  "service": "api-portal",
  "event": "job_finished",
  "request_id": "job:M5JOB...",
  "job_id": "M5JOB...",
  "refund_id": "M5R...",
  "job_type": "observability_probe",
  "job_status": "succeeded",
  "attempt": 1,
  "worker_id": "obs-verifier"
}
```

### 4.3 日志检索实测

```powershell
.\.venv\Scripts\python.exe scripts\search_m5_logs.py `
  --request-id m5-obs-20261220151643 `
  --log-file data/m5_observability_smoke.jsonl
```

实际返回 3 条匹配日志，覆盖门户创建退款、渠道请求和门户提交退款。

### 4.4 回归验证

同一轮执行：

```text
结构化日志验收：6/6 通过
任务队列验收：7/7 通过
异步退款验收：8/8 通过
既有退款/集成/模糊工单测试：18 tests OK
```

---

## 5. 可增加的简历描述

验收材料可复现时，建议写：

> 为退款、异步任务和模拟支付渠道补充 JSON 结构化日志与 `X-Request-ID` 透传，在 worker 日志中关联 `job_id/refund_id`，支持按请求、退款单和任务 ID 回放提交、渠道调用、重试与结算链路，并通过日志注入和敏感信息不落地检查。

版面紧张时可压缩为：

> 实现退款异步链路结构化日志与关联 ID，贯通 HTTP 请求、支付渠道调用和 worker 重试任务，支持按 `request_id/refund_id/job_id` 排障。

**不建议写：**

- “接入 ELK/Loki/SkyWalking/OpenTelemetry/Jaeger”——本轮未部署或导出；
- “完成三服务全链路追踪”——目前只实际覆盖 API Portal 与同机模拟渠道 HTTP 边界，Support/RAG 尚未透传；
- “生产级监控告警”——没有指标聚合、告警规则和线上流量。

---

## 6. 面试官可能追问

### Q1：`request_id`、`refund_id`、`job_id` 的关系是什么？

一次同步 HTTP 请求有一个 `request_id`；退款业务单有稳定的 `refund_id`；异步提交、查询和对账每次执行对应 `job_id`。worker 没有上游 HTTP 请求，因此用 `job:{job_id}` 生成异步链路 ID，同时在日志中保留退款 ID，把异步执行关联回业务单。

### Q2：为什么要校验入站 `X-Request-ID`？

请求头来自外部输入。如果直接写入日志，攻击者可能塞入换行、伪造 JSON 字段或超长字符串，造成日志注入和检索污染。因此只允许有限字符集和长度；不合法时生成服务端 ID，并通过响应头返回。

### Q3：异步任务如何延续请求链路？

请求线程中的 contextvars 不会自动传递给后台 worker。当前为每个 job 建立新的 `trace_context`，使用 `job_id` 作为异步 request_id，并通过任务载荷和 `aggregate_id` 关联 `refund_id`。如果未来引入消息队列，应把原始 `request_id/traceparent` 放入消息头或任务载荷，而不是依赖线程上下文。

### Q4：结构化日志和业务事件表有什么区别？

日志用于记录技术执行过程、耗时、错误和请求路径，适合检索排障；状态事件表记录资金状态迁移，是业务事实和审计依据，需要事务持久化。二者通过 `refund_id/job_id/request_id` 关联，但不能互相替代。

### Q5：如何避免日志泄漏敏感信息？

当前中间件只记录方法、路径、状态码、耗时和路径参数，不记录请求体和请求头；Webhook 签名、数据库密码和渠道密钥不主动打印。验收脚本检查指定 Webhook secret 不出现在日志文件。生产中还应对手机号、银行卡、Authorization 和完整请求/响应做统一脱敏。

### Q6：如果要接入 OpenTelemetry，还缺什么？

需要把当前 contextvars 中的 ID 映射为 trace/span 上下文，出站请求注入 W3C `traceparent`，worker 消费时从消息或任务载荷恢复上下文，并把 span 导出到 Collector/Jaeger/Tempo。当前 JSON 日志是过渡方案，不能声称已经完成分布式追踪。

### Q7：跨服务追踪下一步怎么做？

Support Agent 通过 MCP/HTTP 调 Portal 时，应在 MCP client 或 HTTP client 注入 `X-Request-ID`，Portal 响应和错误日志保留该 ID；RAG 检索服务同样透传。验收时启动 Support、Portal、RAG 三个真实进程，用一个工单 ID 检索三份 JSONL，而不是只在同一进程内模拟。

---

## 7. 当前差距

1. Support/RAG 尚未接入同一日志格式和 header 透传；
2. 未做日志采集、轮转、保留策略和指标告警；
3. 未接入 OpenTelemetry，没有 span 级调用链和耗时瀑布图；
4. Docker/Compose 未验收：本轮复查 `docker` 与 `docker compose` 均不在 PATH，因此没有编写“已一键启动”的结论；
5. 日志检索脚本目前是本地 JSONL 过滤，不是全文检索平台。

---

## 8. 复现文件

```text
app/observability.py
app/main.py
app/m5_async_refunds.py
app/m5_jobs.py
scripts/verify_m5_observability.py
scripts/search_m5_logs.py
data/m5_observability_smoke.json
data/m5_observability_smoke.jsonl
```
