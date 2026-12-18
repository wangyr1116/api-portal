# M1.5 退款沙箱实现与教学手册

> 状态：M1.5 已在本机 MySQL 8.4.9、Python 3.13、FastAPI 0.162 上实跑通过。  
> 本文中的“未验证”只包括真实支付、生产级压测、Agent 自动复测和 RAG 联调；这些都不属于本轮范围。

---

## 1. 本轮实际修改的文件

| 文件 | 关键位置 | 作用 |
|---|---|---|
| [`sql/schema.sql`](../sql/schema.sql#L4) | `request_failures.business_context` 第 15 行；`sandbox_orders` 第 36 行；`refund_requests` 第 68 行 | 新库完整结构、CHECK 约束、外键、幂等唯一键 |
| [`sql/migrations/002_refund_sandbox.sql`](../sql/migrations/002_refund_sandbox.sql) | 整文件 | 旧库增量迁移 SQL |
| [`app/db.py`](../app/db.py#L60) | `apply_m1_5_migration()` 第 60 行；`init_db()` 第 85 行；证据读写第 126–169 行 | 幂等迁移、JSON 字段归一化、失败证据入库 |
| [`app/evidence.py`](../app/evidence.py) | 退款白名单和 `business_context` 提取 | 不保存原始非法金额、请求头、Token 或完整报文 |
| [`app/refunds.py`](../app/refunds.py#L312) | `create_refund()` 第 312 行；订单行锁第 348 行；幂等复查第 364 行；金额校验第 413 行；插入/更新/提交第 422–440 行；冲突回查第 459 行 | 退款事务、状态机、行锁、幂等和数据库异常处理 |
| [`app/main.py`](../app/main.py#L129) | 退款路由第 129 行；订单/退款查询第 162–205 行；参数异常处理第 208 行；业务异常处理第 275 行 | HTTP 契约、request_id、失败证据响应 |
| [`app/seed.py`](../app/seed.py) | 固定订单和重置函数 | 本地演示数据、测试数据重置 |
| [`scripts/migrate_m1_5.py`](../scripts/migrate_m1_5.py) | 迁移入口 | `python scripts/migrate_m1_5.py` |
| [`scripts/reset_demo_data.py`](../scripts/reset_demo_data.py) | 演示/测试重置 | 默认只重置退款表，`--all` 才清空工单和证据 |
| [`scripts/verify_m1_5.py`](../scripts/verify_m1_5.py) | 25 项 HTTP + MySQL 验收 | 含幂等重放、8 并发同键、两笔竞争退款 |
| [`static/index.html`](../static/index.html)、[`static/app.js`](../static/app.js#L150) | 退款表单、订单列表、失败自动带 request_id | 原生页面演示 |
| [`tests/test_refund_domain.py`](../tests/test_refund_domain.py) | 5 个纯逻辑/参数测试 | 哈希、严格整数、证据脱敏 |
| [`tests/test_refund_integration.py`](../tests/test_refund_integration.py#L67) | 8 个 MySQL/HTTP 集成测试 | 状态、金额、幂等、并发、回滚注入 |

---

## 2. 数据库表关系

```mermaid
erDiagram
    request_failures ||--o| tickets : "request_id 唯一关联"
    sandbox_orders ||--o{ refund_requests : "order_no 外键"

    request_failures {
        char request_id PK
        int status_code
        varchar error_code
        json field_errors
        json observed_fields
        json missing_fields
        json business_context
        datetime created_at
    }

    tickets {
        varchar ticket_id PK
        char request_id FK
        text description
        varchar status
    }

    sandbox_orders {
        varchar order_no PK
        varchar status
        bigint total_amount_minor
        bigint refunded_amount_minor
        char currency
    }

    refund_requests {
        varchar refund_id PK
        varchar order_no FK
        varchar idempotency_key UK
        char request_hash
        bigint amount_minor
        varchar status
    }
```

注意：退款失败时还没有成功退款单，因此 `request_failures.business_context` 保存的是“失败那一刻的订单快照”，而不是与 `refund_requests` 建外键。后续订单金额会变化，排查时既要读失败快照，也要查订单当前状态。

### 状态约束

`sandbox_orders.status` 支持：

- `paid`：已支付，累计退款为 0；
- `partially_refunded`：部分退款，`0 < refunded < total`；
- `refunded`：全额退款，`refunded = total`；
- `closed`：关闭，禁止发起新退款。

数据库 CHECK 约束同时保证：

```text
0 <= refunded_amount_minor <= total_amount_minor
```

金额全部使用整数“分”，不使用浮点数。

---

## 3. 一次超额退款的完整时序

以 `ORDER-PARTIAL-001` 为例：总额 10000 分，已退 3000 分，剩余可退 7000 分；页面申请退 8000 分。

```mermaid
sequenceDiagram
    participant U as 浏览器
    participant API as FastAPI 路由
    participant S as refunds.create_refund
    participant DB as MySQL
    participant E as request_failures

    U->>API: POST /api/sandbox/refunds + Idempotency-Key
    API->>API: Pydantic 校验订单号、整数金额、币种、请求头
    API->>S: create_refund(order_no, amount, key)
    S->>DB: 快速查询幂等键
    S->>DB: BEGIN; SELECT order ... FOR UPDATE
    DB-->>S: total=10000, refunded=3000
    S->>S: available=7000；8000 > 7000
    S->>DB: ROLLBACK（没有插入退款单，也没有更新订单）
    S-->>API: raise RefundError(REFUND_AMOUNT_EXCEEDED)
    API->>E: 独立事务保存脱敏 business_context
    E-->>API: request_id
    API-->>U: HTTP 422 + request_id + allowed=7000
    U->>API: POST /api/tickets {request_id, description}
    API->>DB: tickets 唯一约束保证重复提交只返回原工单
```

成功退款时，最后几步变为：

```text
INSERT refund_requests
UPDATE sandbox_orders.refunded_amount_minor/status
COMMIT
```

插入退款单和更新订单金额必须在同一个事务里；任何一步失败都 `ROLLBACK`，不能只留下退款记录或只更新累计金额。

---

## 4. 启动、迁移和重置命令

### 4.1 启动 MySQL

```powershell
cd D:\llm-learning\api-portal
.\scripts\start-local-mysql.ps1
```

本机 MySQL 端口是 `3307`，`root` 空密码，数据库名 `api_portal`。

2026-12-18 重启时再次遇到 MySQL 8.4.9 Windows 免安装版的 undo 文件误判。启动脚本已加入一次性恢复逻辑：识别到 `MY-013039 ... undo file already exists` 后，把 undo 文件移动到 `.mysql-undo-backup-restart-*` 再重启；业务表文件不会被移动。

### 4.2 迁移旧库

```powershell
.\.venv\Scripts\python.exe scripts\migrate_m1_5.py
```

该命令幂等：

- 新库直接由 `sql/schema.sql` 建齐四张表；
- 旧库检查 `request_failures.business_context` 是否存在，不存在才 `ALTER TABLE`；
- `sandbox_orders`、`refund_requests` 使用 `CREATE TABLE IF NOT EXISTS`。

实跑迁移前，开发库有 3 条 M1 工单和 3 条失败记录；迁移后仍可查询。

### 4.3 写入演示订单

```powershell
.\.venv\Scripts\python.exe scripts\reset_demo_data.py
```

默认只清空 `refund_requests` 和 `sandbox_orders` 并重建四个固定订单，保留 M1 工单与失败证据。

只有明确要清空工单和失败记录时才使用：

```powershell
.\.venv\Scripts\python.exe scripts\reset_demo_data.py --all
```

### 4.4 启动页面

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

打开：

- 页面：<http://127.0.0.1:8010/>
- Swagger：<http://127.0.0.1:8010/docs>

---

## 5. 页面走查：我点了什么，数据去了哪里

1. 打开页面，右上角“退款业务沙箱”会请求 `GET /api/sandbox/orders`。
2. 点击“填入超额示例”，表单填入：
   - `ORDER-PARTIAL-001`
   - `8000` 分
   - 一个新的 `Idempotency-Key`
3. 点击“发送退款”，浏览器执行 [`submitRefund()`](../static/app.js#L150)，发送：

   ```http
   POST /api/sandbox/refunds
   Content-Type: application/json
   Idempotency-Key: ui-...
   ```

   ```json
   {
     "order_no": "ORDER-PARTIAL-001",
     "amount_minor": 8000,
     "currency": "CNY"
   }
   ```

4. FastAPI 路由是 [`create_sandbox_refund()`](../app/main.py#L129)。Pydantic 把 JSON 转成 `RefundCreateRequest`，请求头转成 `idempotency_key` 参数。
5. 路由调用 [`create_refund()`](../app/refunds.py#L312)。函数先查幂等记录，再开启事务并执行 `SELECT ... FOR UPDATE`。
6. 服务端发现 `8000 > 7000`，抛出 `RefundError`；退款事务回滚。
7. [`handle_refund_error()`](../app/main.py#L275) 生成 32 位 `request_id`，调用 `save_request_failure()` 独立保存失败快照。
8. 页面显示 `REFUND_AMOUNT_EXCEEDED`、`request_id` 和 `business_context`，并自动把 ID 填入工单表单。
9. 填写描述并提交后，复用 M1 的 `POST /api/tickets` 和 `uk_tickets_request_id` 唯一约束。
10. 工单列表和详情通过 `GET /api/tickets`、`GET /api/tickets/{id}`、`GET /api/tickets/{id}/failure` 读回。

---

## 6. 亲手运行 SQL

当前开发库保留了一条可直接演示的退款工单：

```sql
SELECT t.ticket_id,
       t.request_id,
       t.status,
       f.status_code,
       f.error_code,
       f.error_summary,
       f.business_context,
       f.created_at
FROM tickets AS t
INNER JOIN request_failures AS f
    ON f.request_id = t.request_id
WHERE t.ticket_id = 'T20261218141452559913eeb4f91b';
```

对应 `request_id`：

```text
70ddc9fe5e544a9fa8bb48a7b7717af9
```

查询订单当前状态：

```sql
SELECT order_no,
       status,
       total_amount_minor,
       refunded_amount_minor,
       total_amount_minor - refunded_amount_minor AS available_minor
FROM sandbox_orders
WHERE order_no = 'ORDER-PARTIAL-001';
```

查询退款历史：

```sql
SELECT refund_id, order_no, amount_minor, status, created_at
FROM refund_requests
WHERE order_no = 'ORDER-PARTIAL-001'
ORDER BY created_at;
```

命令行进入 MySQL：

```powershell
$mysql = "D:\llm-learning\tools\mysql-8.4.9\PFiles64\MySQL\MySQL Server 8.4\bin\mysql.exe"
& $mysql -h 127.0.0.1 -P 3307 -u root api_portal
```

---

## 7. 四个 MySQL 小实验

实验前可重置退款数据：

```powershell
.\.venv\Scripts\python.exe scripts\reset_demo_data.py
```

### 实验 1：观察事务提交和回滚

打开两个 MySQL 连接 A、B。

**A 会话：开启事务并修改，但先不提交。**

```sql
BEGIN;

SELECT order_no, status, refunded_amount_minor
FROM sandbox_orders
WHERE order_no = 'ORDER-PAID-001';

UPDATE sandbox_orders
SET refunded_amount_minor = 1000,
    status = 'partially_refunded'
WHERE order_no = 'ORDER-PAID-001';
```

**B 会话：读取已提交数据，应仍看到 `0` 和 `paid`。**

```sql
SELECT order_no, status, refunded_amount_minor
FROM sandbox_orders
WHERE order_no = 'ORDER-PAID-001';
```

**A 会话回滚：**

```sql
ROLLBACK;
```

B 再次查询仍为初始值。若 A 最后执行的是 `COMMIT`，B 在新事务中会看到 `1000/partially_refunded`。

对应代码：[`_apply_refund_to_order()`](../app/refunds.py#L272)、[`connection.commit()`](../app/refunds.py#L440)、异常时 [`connection.rollback()`](../app/refunds.py#L441-L450)。

面试追问：为什么退款插入和订单更新不能分成两个自动提交事务？  
答：中间任意一步失败都会产生“有退款单但金额没更新”或“金额更新但没有退款单”的部分提交，破坏资金对账。

---

### 实验 2：两个连接观察 `FOR UPDATE` 行锁

**A 会话：**

```sql
BEGIN;

SELECT order_no, status, refunded_amount_minor
FROM sandbox_orders
WHERE order_no = 'ORDER-PAID-001'
FOR UPDATE;
```

不要执行 `COMMIT`。

**B 会话：**

```sql
SELECT order_no, refunded_amount_minor
FROM sandbox_orders
WHERE order_no = 'ORDER-PAID-001'
FOR UPDATE;
```

B 会等待 A 释放锁。

可在第三个连接查看锁：

```sql
SELECT ENGINE_TRANSACTION_ID,
       OBJECT_SCHEMA,
       OBJECT_NAME,
       LOCK_TYPE,
       LOCK_MODE,
       LOCK_STATUS,
       LOCK_DATA
FROM performance_schema.data_locks
WHERE OBJECT_NAME = 'sandbox_orders';
```

回到 A：

```sql
COMMIT;
```

A 提交或回滚后，B 获得锁并返回。

对应代码：[`_get_order(..., for_update=True)`](../app/refunds.py#L112-L124)，退款主流程在第 348 行调用。

面试追问：已经有幂等唯一键，为什么还需要行锁？  
答：唯一键保护“同一个幂等键不能插入两次”，但两笔不同幂等键的退款会竞争同一订单余额。行锁让它们串行读取和更新累计金额，避免两个事务都基于旧余额通过校验后超额退款。

---

### 实验 3：相同幂等键连续请求只有一条退款单

先重置数据并启动 API，然后在 PowerShell 中执行：

```powershell
$body = '{"order_no":"ORDER-PAID-001","amount_minor":1000,"currency":"CNY"}'
$headers = @{ "Idempotency-Key" = "manual-same-key-001" }

$first = Invoke-WebRequest `
  -Method Post -Uri http://127.0.0.1:8010/api/sandbox/refunds `
  -Headers $headers -ContentType "application/json" -Body $body
Write-Host "第一次：$($first.StatusCode)"

$second = Invoke-WebRequest `
  -Method Post -Uri http://127.0.0.1:8010/api/sandbox/refunds `
  -Headers $headers -ContentType "application/json" -Body $body
Write-Host "第二次：$($second.StatusCode)"
```

预期：

- 第一次 `201 Created`；
- 第二次 `200 OK`，返回同一个 `refund_id`；
- 数据库只有一条记录。

```sql
SELECT refund_id, amount_minor, status
FROM refund_requests
WHERE idempotency_key = 'manual-same-key-001';
```

如果相同键但把金额改成 `2000`，服务返回 `409 IDEMPOTENCY_KEY_CONFLICT`，不能用同一个键发起另一笔不同退款。

注意：当前契约是“只持久化成功退款的幂等结果”。超额、参数错误等业务失败不会占用幂等键；请求结果不确定（如超时、锁等待失败）时，调用方应使用相同键和相同参数重试。

---

### 实验 4：两笔并发退款竞争剩余金额

重置退款数据：

```powershell
.\.venv\Scripts\python.exe scripts\reset_demo_data.py
```

在 PowerShell 7 中并发发出两笔 6000 分退款，订单总额只有 10000 分：

```powershell
1..2 | ForEach-Object -Parallel {
    $i = $_
    $body = '{"order_no":"ORDER-PAID-001","amount_minor":6000,"currency":"CNY"}'
    $headers = @{ "Idempotency-Key" = "manual-race-$i" }

    try {
        $response = Invoke-WebRequest `
            -Method Post -Uri http://127.0.0.1:8010/api/sandbox/refunds `
            -Headers $headers -ContentType "application/json" -Body $body
        Write-Host "请求 $i => $($response.StatusCode)"
    } catch {
        $code = [int]$_.Exception.Response.StatusCode
        Write-Host "请求 $i => $code"
    }
} -ThrottleLimit 2
```

预期一笔 `201`，另一笔 `422 REFUND_AMOUNT_EXCEEDED`。查询：

```sql
SELECT refunded_amount_minor, status
FROM sandbox_orders
WHERE order_no = 'ORDER-PAID-001';

SELECT COUNT(*) AS refund_count
FROM refund_requests
WHERE order_no = 'ORDER-PAID-001';
```

预期累计退款为 `6000`，退款单数为 `1`。

也可以直接运行完整验收脚本中的并发场景：

```powershell
$env:DB_NAME = "api_portal_test"
.\.venv\Scripts\python.exe scripts\verify_m1_5.py --base-url http://127.0.0.1:8011
```

这是本机两个/八个请求的功能一致性验证，不是生产级高并发压测，不能表述成 QPS 或性能指标。

---

## 8. request_id、证据和幂等的关键理解

### request_id 是谁生成的？

由 FastAPI 异常处理流程在服务端生成：

```python
request_id = uuid.uuid4().hex
```

只有脱敏证据成功写入 `request_failures` 后，接口才把它返回给前端。前端提交工单时只传 `request_id` 和描述，报错详情以服务端数据库记录为准。

### 为什么失败证据要在退款事务回滚后单独保存？

退款事务回滚是为了撤销未成功的退款插入和订单更新；失败证据是另一个独立事务，用来记录“这次请求为什么被拒绝”。不能把证据插入和退款业务更新放在同一个会回滚的事务里，否则业务回滚后失败日志也消失。

### `business_context` 保存什么？

只保存白名单内的合成业务字段：

- `order_no`；
- `requested_amount_minor`；
- `allowed_refundable_amount_minor`；
- `total_amount_minor`、`refunded_amount_minor`；
- `order_status`、`currency`；
- `idempotency_key`；
- 已存在退款单的关联 ID。

不保存完整请求体、Authorization、Cookie、Token、签名或任意用户自由文本。浮点和布尔金额不会被当成合法整数金额保存。

### 全额退款成功后响应丢失，重试为什么不能返回状态冲突？

第一次请求已经提交，订单状态变成 `refunded`。如果重试时先检查订单状态，就会错误地返回 `INVALID_ORDER_STATUS`。因此服务先查幂等记录；相同键、相同参数直接返回原退款结果。进入订单锁后还会复查一次幂等键，防止等待行锁期间前一个事务刚好完成。

---

## 9. 已实跑测试结果

2026-12-18 实际输出：

- 单元测试：10 个通过；
- 指定 `DB_NAME=api_portal_test` 后全量测试：18 个通过；
- M1 回归 `scripts/verify_m1.py`：19 项通过；
- M1.5 HTTP/MySQL 验收 `scripts/verify_m1_5.py`：25 项通过。

覆盖：

- 部分退款、累计金额和状态更新；
- 全额退款和全额后原幂等重放；
- 超额退款、订单金额不变、证据落库并创建工单；
- 未知订单 404；
- 关闭订单 409；
- 浮点/布尔/字符串金额 422；
- 相同键相同报文 200 原单；
- 相同键不同报文 409；
- 8 个相同幂等键并发只生成一张退款单；
- 两笔不同退款竞争余额时不能超额；
- 注入更新异常后退款插入和订单更新整体回滚。

测试库重置命令会清空 `api_portal_test` 的业务表、工单和失败记录；不要对未备份的重要库使用 `--all`。

---

## 10. 当前限制和后续边界

- 没有真实支付、银行通道、鉴权、租户隔离和生产审计；
- 没有退款审核流、异步退款、分页、搜索和完整工单状态机；
- 没有引入 Redis、消息队列、Docker Compose 或 CI，因为当前单机演示尚未出现必须使用它们的瓶颈；
- 幂等记录只覆盖成功退款，业务拒绝不占用键；
- 并发测试是本机功能正确性测试，不是性能压测；
- M2 中 Agent 只能查询证据、使用独立合成订单执行明确授权的复测，不能自行修改真实订单金额或直接改数据库伪造成功；
- M2 的 AgentRun 回填、Support Agent HTTP 适配和 RAG 错误码 Runbook 不在本轮实现。
