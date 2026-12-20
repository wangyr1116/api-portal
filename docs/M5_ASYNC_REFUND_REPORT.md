# M5 P0C：退款异步化、金额预占、Webhook 幂等与对账补偿报告

> 日期：2026-12-20  
> 隔离数据库：`api_portal_m5` @ `127.0.0.1:3307`  
> 状态：**核心异步退款链路已在真实 MySQL 8.4.9 + 本地 HTTP 模拟支付渠道上验证通过。**  
> 代码仅保留本地工作区，不提交、不推送，等待独立验收。

## 1. 对应 JD 要求

本阶段对应 JD 调研中的支付/后端定向要求：

- **J21 跨境支付后端**：支付状态机、Webhook HMAC、接口幂等、超时兜底、重试记录。
- **J22 电商支付后端**：订单/退款/对账、MQ 异步任务、补偿、日志监控和回归测试。
- **J23 支付体系后端**：预扣/实扣/冲正、支付回调幂等防重、状态机、渠道/业务对账和最终一致性。
- **J25 字节直播钱包支付后台实习**：退款/对账、资金安全、高并发一致性、MySQL/MQ/Redis。

25 条 JD 人工编码中，MySQL/事务/状态持久化为 21/25；支付定向样本中，支付幂等、回调、状态机、对账和补偿是高频差异化要求。

## 2. 解决的业务问题

M1–M4 的退款沙箱主要覆盖同步退款、金额校验、行锁、幂等键冲突和失败证据。真实支付链路中，网关超时并不代表退款失败，渠道可能已经受理；同时还存在 Webhook 重复投递、乱序通知、回调与主动查询并发、处理中任务崩溃恢复等问题。

本阶段新增独立 M5 资金模型，不改动 M1–M4 同步退款表语义：

1. **金额预占**：创建退款时在同一事务内增加 `reserved_amount_minor`，可退余额按 `total - reserved - settled` 计算。
2. **五态状态机**：`pending → processing/unknown → succeeded/failed`，终态不可被旧事件回退。
3. **事务外 HTTP**：先提交退款单、预占和尝试计数，再调用模拟支付渠道，避免数据库事务内等待外部 HTTP。
4. **超时未知**：渠道 504、连接失败或超时时进入 `unknown`，保留渠道退款号，不换幂等键、不直接判定失败。
5. **明确失败释放**：渠道业务拒绝时进入 `failed`，释放预占金额。
6. **成功结算**：Webhook 或主动查询确认成功后，将预占金额转为已结算金额。
7. **Webhook 安全与幂等**：校验 HMAC-SHA256 签名；`event_id` 唯一约束处理重复投递；`event_seq` 和终态判断处理乱序/迟到事件。
8. **主动查询与对账**：扫描 `processing/unknown` 退款，调用渠道查询并复用同一套终态迁移；记录对账批次和明细。
9. **崩溃恢复入口**：恢复扫描可重新提交未发送的 `pending` 退款，或查询已有渠道句柄的处理中/未知退款。
10. **全量过程留痕**：退款尝试、状态迁移、Webhook 事件和对账批次分别落表，可按 `refund_id` 回放。

## 3. 数据模型

```mermaid
erDiagram
    m5_wallet_orders ||--o{ m5_refund_requests : has
    m5_refund_requests ||--o{ m5_refund_attempts : records
    m5_refund_requests ||--o{ m5_refund_state_events : transitions
    m5_refund_requests ||--o{ m5_webhook_events : receives
    m5_channel_refunds ||--o| m5_refund_requests : maps_channel_id

    m5_wallet_orders {
        string order_no PK
        bigint total_amount_minor
        bigint reserved_amount_minor
        bigint settled_amount_minor
        bigint version
    }
    m5_refund_requests {
        string refund_id PK
        string order_no FK
        string idempotency_key UK
        char request_hash
        bigint amount_minor
        string status
        string channel_refund_id
        int attempt_count
        int query_count
        bigint channel_event_seq
        datetime next_retry_at
    }
    m5_webhook_events {
        string event_id PK
        string refund_id FK
        string event_type
        bigint event_seq
        string payload_hash
        string process_status
    }
```

迁移文件：`sql/migrations/005_m5_async_refunds.sql`。

## 4. 关键时序

### 4.1 超时后主动查询补偿

```mermaid
sequenceDiagram
    participant C as 调用方
    participant P as API Portal
    participant DB as MySQL
    participant Ch as 模拟支付渠道

    C->>P: POST /api/m5/refunds（Idempotency-Key）
    P->>DB: 锁订单、校验余额、预占金额、写 pending
    DB-->>P: commit
    P->>Ch: POST /m5-channel/refunds
    Ch-->>P: 504 GATEWAY_TIMEOUT（渠道可能已受理）
    P->>DB: 保存 channel_refund_id，状态=unknown
    C->>P: POST /refunds/{id}/query 或对账任务扫描
    P->>Ch: GET /m5-channel/refunds/{channel_id}
    Ch-->>P: succeeded
    P->>DB: 行锁内 reserved-=amount、settled+=amount、状态=succeeded
```

### 4.2 Webhook 与主动查询并发

回调和查询都先 `SELECT ... FOR UPDATE` 锁定退款行，再执行终态迁移。第一个事务完成预占转结算和状态更新；第二个事务看到终态后只记录重复/忽略结果，不再更新订单金额，因此不会重复结算。

## 5. 实际运行验证

### 5.1 M5 真实链路验收

启动项目内 MySQL 8.4.9：

```powershell
cd D:\llm-learning\api-portal
.\scripts\start-local-mysql.ps1
```

运行验收脚本：

```powershell
$env:DB_NAME="api_portal_m5"
$env:DB_PORT="3307"
.\.venv\Scripts\python.exe scripts\verify_m5_async_refunds.py
```

实际结果：**8/8 通过**。

| 验收项 | 实际断言 |
|---|---|
| 金额预占与超额拒绝 | 10000 分订单预占 6000 后，4001 分申请返回 `REFUND_AMOUNT_EXCEEDED`，预占仍为 6000。 |
| 幂等重放与参数冲突 | 同键同参数返回原退款且 `created=false`；同键不同金额返回 `IDEMPOTENCY_KEY_CONFLICT`。 |
| 明确渠道失败 | `fail_fast` 返回 422，退款 `failed`，预占释放，`reserved=0/settled=0`。 |
| 超时未知与查询补偿 | 504 后状态为 `unknown` 且保存渠道号；查询成功后 `succeeded`，`reserved=0/settled=3000`。 |
| Webhook 安全/幂等/乱序 | 正确签名首次 `applied`；相同 `event_id` 返回 `duplicate`；旧序号事件 `ignored_stale`；错误签名返回 401。 |
| 回调与查询并发 | 两线程并发处理同一成功结果，订单只结算 1800 分，成功状态迁移只有 1 条。 |
| 崩溃恢复入口 | 未提交的 `pending` 退款被恢复扫描选中并提交到渠道，`attempt_count >= 1`。 |
| 对账批次 | 生成 `M5REC...` 对账运行记录，返回 checked/succeeded/failed/unknown 统计。 |

完整机器结果：`data/m5_async_refund_smoke.json`。

### 5.2 M1–M4 回归

使用 `api_portal_test` 运行既有 unittest：

```powershell
$env:DB_PORT="3307"
.\.venv\Scripts\python.exe -m unittest `
  tests.test_refund_domain `
  tests.test_refund_integration `
  tests.test_m3_fuzzy_tickets
```

实际结果：

```text
Ran 18 tests in 3.002s

OK
```

该回归使用 `api_portal_test`，M5 验收使用 `api_portal_m5`，未重置 `api_portal_m4`。

## 6. HTTP 入口

| 方法与路径 | 用途 |
|---|---|
| `POST /api/m5/orders` | 创建 M5 钱包订单。 |
| `POST /api/m5/refunds` | 创建退款并预占金额，必须传 `Idempotency-Key`。 |
| `POST /api/m5/refunds/{id}/submit` | 事务外调用模拟支付渠道。 |
| `POST /api/m5/refunds/{id}/query` | 主动查询渠道并补偿状态。 |
| `POST /api/m5/recovery/run` | 扫描 pending/processing/unknown 并恢复提交或查询。 |
| `POST /api/m5/reconciliation/run` | 执行主动对账批次。 |
| `POST /api/m5/webhooks/payment` | 接收 HMAC 签名支付回调。 |
| `GET /api/m5/refunds/{id}` | 查询退款状态。 |
| `POST /m5-channel/refunds` | 模拟支付渠道退款接口。 |
| `GET /m5-channel/refunds/{id}` | 模拟渠道查询接口。 |

## 7. 验收后候选简历表述

> 以下表述需经独立验收后写入正式简历；当前已有本地真实 MySQL/HTTP 验证证据，但尚未做跨进程 kill 崩溃、真实消息队列和 Redis 验证。

**推荐保守版本：**

> 实现退款异步状态机与金额预占，支持渠道超时 unknown、HMAC Webhook 幂等、乱序事件保护、主动查询/对账补偿和失败释放；通过行锁与条件更新保证回调和查询并发时只结算一次，8 个资金一致性场景及 18 项既有回归测试通过。

**若后续补齐调度/队列，可扩展：**

> 基于 DB 任务表/消息队列实现退款超时恢复与对账重试，补充退避、最大重试、死信和重复消费验证。

## 8. 面试追问预案

1. **为什么预占和结算分开？**  
   退款处理中不能把可退余额立即加回，否则可能超额退款；但也不能直接记为已退款，因为渠道尚未确认成功。预占表达“资金可能流出”的中间态，成功后转结算，失败后释放。

2. **超时为什么不能直接失败重试？**  
   超时只代表调用方没收到响应，渠道可能已经创建退款。直接失败或换新幂等键可能造成重复退款；应保留原幂等键和渠道句柄，进入 unknown 并查询/对账。

3. **Webhook 和主动查询同时成功怎么办？**  
   两者都锁同一退款行，并在终态迁移前检查当前状态。金额更新带 `reserved >= amount` 条件，成功结算 SQL 只在状态迁移事务中执行；第二个终态执行者不会再次改订单金额。

4. **重复回调和乱序回调如何区分？**  
   相同 `event_id` 由主键唯一约束识别为重复投递；不同事件但序号更旧则由 `event_seq` 与当前 `channel_event_seq` 比较后忽略。已终态退款不允许被 processing 等旧事件回退。

5. **为什么不能在数据库事务里直接 HTTP 调用渠道？**  
   外部响应时间不可控，长事务会持有订单/退款行锁，降低并发并可能造成锁等待。当前先提交本地状态，再在事务外发 HTTP，根据响应开启新事务更新。

6. **对账任务重复执行会不会重复结算？**  
   对账本身只查询并调用统一状态迁移；终态和金额条件更新保证幂等。后续若引入定时调度，还需要分布式锁或任务唯一键避免多实例重复扫描。

7. **当前实现与真实支付平台还有什么差距？**  
   模拟渠道与门户在同一 MySQL 实例、测试通过线程模拟并发；尚未验证真实进程被 kill 后的恢复、跨网络分区、渠道证书/mTLS、退款手续费、部分退款和对账文件批处理。

## 9. 未完成边界

- 尚未实现最大重试次数、指数退避调度器、死信任务和 Redis/MQ；当前只有 `attempt_count`、`next_retry_at`、恢复扫描和尝试记录。
- “崩溃恢复”目前通过新调用模拟任务中断后的 pending/unknown 扫描验证，尚未主动 `kill -9` MySQL 或 API 进程。
- Webhook 接口已通过 FastAPI TestClient 验证签名和数据库处理；尚未启动独立 Uvicorn 门户进程做跨进程回调演示。
- 未将 M5 状态同步回 M3 Support 工单；后续可把 `unknown/succeeded/failed` 作为排障 Agent 的真实业务证据。
