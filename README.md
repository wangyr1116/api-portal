# API Portal · 异步退款与异常工单

**版本与入口**　当前分支为分库部署版。[工单调查工作台](https://github.com/wangyr1116/support-agent/tree/delivery/refund-split#体验工作台)（18746）使用临时沙箱，演示付款故障、商家报障、人工查单和隔离复测。[Docker Compose 联调](https://github.com/wangyr1116/api-portal/tree/delivery/refund-split#快速部署推荐)（18020）用于基础诊断、门户与知识库联调、数据恢复。两者均需 Support 和 Portal 的 `delivery/refund-split` 分支，Compose 另配 RAG 的 `main`。

[商家门户实拍](https://github.com/wangyr1116/wangyr1116/blob/main/assets/merchant-portal.png) · 打开 `/report` 查看工单、退款金额和渠道记录，展开技术详情可核对原始数据。

[双窗口演示](https://github.com/wangyr1116/support-agent/tree/delivery/refund-split#双窗口演示)　在临时沙箱的商家门户中创建订单并模拟付款。渠道超时或拒付时，商家可选择是否提交故障单，也可以直接新建工单。

收银台使用同步退款沙箱。异步退款演示从 `POST /api/m5/orders` 创建测试订单开始，通过 `POST /api/m5/refunds` 发起退款。

商家通过 FastAPI 提交退款申请。门户先校验可退额度，再由后台 Worker 调用模拟支付渠道。渠道迟迟没有返回结果时，门户会保留预占额度，创建关联工单，让支持人员跟踪原退款。

[故障实验指南](https://github.com/wangyr1116/api-portal/blob/delivery/refund-split/docs/FAULT_SUITE.md) · [工单排障服务](https://github.com/wangyr1116/support-agent/tree/delivery/refund-split) · [排障知识库](https://github.com/wangyr1116/rag-qa-system) · [分库版验收记录](https://github.com/wangyr1116/api-portal/blob/delivery/refund-split/docs/SPLIT_SANDBOX.md)

**当前分支为分库版。** 商家和渠道使用同一 MySQL 实例中的两个数据库，分别授权。Docker Compose 使用新数据卷，旧单库数据不会自动迁移。

## 核心设计

| 业务问题 | 实现 |
|---|---|
| 并发超额退款、重复请求 | MySQL 事务、订单行锁、金额预占、幂等键 |
| 渠道超时、回调丢失 | 原退款查询、Webhook 验签和终态保护、对账补偿 |
| 任务丢失或重复执行 | 同事务 Outbox、租约与 SKIP LOCKED、退避、死信重放 |
| 故障排查 | 自动幂等建单、退款与任务证据、跨服务 request_id、人工确认 |

```mermaid
flowchart LR
  U[退款申请] --> P[Portal / MySQL]
  P --> W[Outbox / Worker]
  W --> C[模拟支付渠道]
  P -->|查单| C
  C -->|签名回调| P
  P -->|异常工单| S[Support Agent]
  S -->|检索| R[RAG / Redis]
  S -->|诊断回填| P
  P --> V[接入方确认]
```

## 快速部署（推荐）

需要 Git、Docker Desktop 或 Docker Engine + Compose，以及 Python 3（仅复跑验收脚本使用）。首次构建需下载依赖和 Embedding 模型。模型 API Key 仅在动态 Agent 与生成式问答时需要，固定 Workflow 和检索可以直接演示。

在一个**空目录**执行以下命令，三个仓库必须互为相邻目录。

```bash
git clone --branch delivery/refund-split https://github.com/wangyr1116/api-portal.git
git clone --branch delivery/refund-split https://github.com/wangyr1116/support-agent.git support-agent-ticket-rules
git clone https://github.com/wangyr1116/rag-qa-system.git
cd api-portal
docker compose -f compose.m5.yml config --quiet
docker compose -f compose.m5.yml up -d --build
docker compose -f compose.m5.yml ps -a
```

等待 MySQL、Redis 健康检查完成、Init 成功退出以及 RAG 完成模型加载。访问：

| 入口 | 功能 |
|---|---|
| [门户 API 文档](http://127.0.0.1:18010/docs) | 创建测试订单和异步退款、查询原退款 |
| [支持工作台](http://127.0.0.1:18020/m3) | 查看异常工单、执行 Workflow / Hybrid / Agent |
| [接入方工单](http://127.0.0.1:18010/report) | 查看诊断回填、确认结案 |
| [RAG API 文档](http://127.0.0.1:18000/docs) | 文档维护、检索与缓存 |

需要启用真实模型时，在启动 Compose 前将 `DEEPSEEK_API_KEY` 配置为当前终端环境变量，或写入本地 `.env`。不要提交实际密钥。服务日志使用 `docker compose -f compose.m5.yml logs -f portal worker rag support` 查看。

## 五分钟业务演示与验收

首次启动可能需要下载模型。等待 `curl.exe http://127.0.0.1:18000/health` 成功返回后再运行验收。

1. 在门户 `/docs` 调用 `POST /api/m5/orders` 创建总额 8000 分的测试订单。
2. 先执行下方故障配置命令，再调用 `POST /api/m5/refunds` 申请 3000 分，使用相同的全新 `Idempotency-Key`。
3. Worker 异步提交，渠道超时触发自动建单；在支持工作台查看该退款的关联工单。原退款经 Worker 查询或调用 `/api/m5/refunds/{refund_id}/query` 确认成功。
4. 运行 Workflow 诊断，门户进入待确认后，在 `/report` 确认结案。全程沿用原退款单。

### 独立故障注入与恢复验证

重新构建并初始化 M5 后，在 api-portal 目录执行。下例为一次性测试配置，每次演示请换新键。

```powershell
docker compose -f compose.m5.yml exec -T channel python -m app.channel_faults demo-070 --response 504
```

在门户中填写请求头 `Idempotency-Key: demo-070`，请求体只带订单号、金额和币种。旧请求体的 scenario 会返回 422。渠道首次受理时在同一事务中消费配置并写入渠道退款记录，重试复用已有记录。计划默认 600 秒有效，未消费时可用同一命令将参数替换为 `--clear`。过期规则在匹配时清理。

- `--outcome success|failure|hold|reject` 控制异步成功、异步失败、持续处理中、立即拒绝。默认成功。
- `--response 504` 模拟网关错误并返回渠道号。立即拒绝固定返回 422。
- `--delay-ms 3500` 在渠道提交后延迟首个响应，超过默认 2 秒客户端超时。延迟占用模拟渠道请求线程，限本地小规模测试。
- 渠道 Worker 每 0.5 秒检查到期记录，默认等待 3 秒（M5_CHANNEL_SETTLE_SECONDS）。查询只读。旧库保留历史场景列，商家不再发送该字段。

运行 `python scripts/verify_fault_isolation.py`，用独立 MySQL 测试库和本地 HTTP 复现两种超时。测试关闭自动结算与回调以固定观察时刻。一组在入库后延迟 1500 毫秒，一组把请求送到不转发的测试监听端口，两组客户端超时均为 500 毫秒。所选证据同为 unknown、无渠道号、预占 7000 分、HTTP 记录 0（未收到响应）、CHANNEL_UNKNOWN。独立核查渠道记录数分别为 1 和 0。仅凭这些证据无法确认是否受理。恢复后沿用原键提交，再推进渠道结算并查单，验证每组仅有一笔渠道记录且只结算一次。该实验检查后端恢复流程。工单诊断另见[快照回放与评分](docs/FAULT_SUITE.md)。

非 Compose 单库兼容环境升级前先运行 `python init_db.py`，再重启渠道、门户和商家 Worker。渠道端 `M5_WEBHOOK_URL` 默认为 `http://127.0.0.1:8010/api/m5/webhooks/payment`，Compose 使用服务名 portal。空字符串关闭发送，恢复配置后会继续消费积压通知。两端使用相同的 `M5_WEBHOOK_SECRET`，默认值仅供本地演示。

在配置好测试 MySQL 的环境中运行 `python scripts/verify_channel_worker.py` 和 `python scripts/verify_channel_delivery.py`，分别验证独立结算、通知投递及查单兜底。两者都会创建独立测试库。

自动验收（默认写入已忽略的 `data/m5_docker_acceptance/`）：

```bash
python scripts/verify_m5_docker_compose.py pre
```

如需验证容器重建后的持久化，可在演示环境执行以下命令，命名卷保留。

```bash
docker compose -f compose.m5.yml down
docker compose -f compose.m5.yml up -d
python scripts/verify_m5_docker_compose.py post
```

**历史单库验收结果**：异步退款 8/8、Outbox 7/7、跨服务 13/13、Docker 业务 14/14、卷恢复 7/7。原始证据见 [部署报告与验收记录](docs/M5_DOCKER_DEPLOYMENT_REPORT.md)。项目使用合成业务数据及模拟渠道，部署范围为单机多服务。

## 代码导航

- `app/m5_async_refunds.py`：金额预占、渠道交互、回调、查询与对账。
- `app/m5_jobs.py`：Outbox、Worker、租约、重试与死信。
- `app/tickets.py`、`app/agent_runs.py`：工单和诊断结果回填。
- `compose.m5.yml`、`Dockerfile`：多服务部署。
- `scripts/verify_m5_docker_compose.py`：端到端验收。

<details>
<summary>历史版本教程、非 Docker 安装、SQL 和专项验收</summary>

## M5 异步退款与任务恢复（本地沙箱）

以下为非 Compose 单库兼容模式。使用同一个测试数据库启动门户、模拟支付渠道和 Worker。先运行 `python init_db.py` 应用 M1–M5 迁移。示例 PowerShell：

```powershell
$env:DB_NAME='api_portal_m5'
$env:DB_PORT='3307'
python init_db.py
python -m uvicorn app.main:app --port 8010
```

其他两个终端设置相同 DB_NAME/DB_PORT，分别运行 `python -m uvicorn app.main:m5_channel_app --port 8022` 和 `python scripts/run_m5_worker.py --loop`，门户及 Worker 默认渠道地址为本地 8022（可设置 M5_CHANNEL_BASE_URL）。在门户 `/docs` 使用 `/api/m5/orders`、`/api/m5/refunds`、`/api/m5/jobs` 查看完整链路；回调及对账演示见 [异步退款报告](docs/M5_ASYNC_REFUND_REPORT.md)。测试脚本 `scripts/verify_m5_async_refunds.py`、`verify_m5_job_queue.py`、`verify_m5_job_trace.py`、`verify_m5_dead_letter_replay.py`、`verify_m5_observability.py` 各自创建隔离数据库。

MySQL 事务同时保存退款预占与 Outbox 任务，Worker 使用行锁、租约、退避与死信；过期 Worker 的完成/失败更新受领取者及领取时间条件保护。实际验收：既有测试 28 项，退款 8/8、队列 7/7、任务 Trace 7/7、死信 7/7、日志 6/6。模拟渠道使用合成数据；M5 异步退款通过退款号关联原工单系统，unknown 或退款任务耗尽重试时自动幂等建单。Support 从工单详情读取原退款、订单金额、渠道调用和任务证据；退款终态核验后由接入方确认结案。全服务 Docker Compose 构建、业务冒烟和命名卷恢复已单独验收，详见上文与 Docker 报告。


## 早期退款沙箱设计

- **交易一致性**：事务内使用 `SELECT ... FOR UPDATE` 读取最新余额，原子写入退款单并更新订单累计金额和状态。
- **请求幂等**：同键同参数返回原退款单，同键不同参数返回冲突；工单通过唯一约束防止重复提交。
- **证据关联**：明确失败工单绑定 `request_id`，主动报障允许缺少初始证据，并记录后续调查发现的业务标识。
- **受控复测**：通过 `run_id` 关联工单，门户校验用例，使用隔离订单或原幂等参数验证业务状态。接入方确认后结案。

## 联动演示

| 页面 | 功能 |
|---|---|
| [门户首页](http://127.0.0.1:8010/) | 查询订单、申请退款、从失败记录创建工单 |
| [主动报障](http://127.0.0.1:8010/report) | 描述问题、查看证据和诊断结果、确认结案 |
| [Support 工作台](http://127.0.0.1:8020/m3) | 选择固定 Workflow 或动态 Agent，查看轨迹与复测 |

三个服务的启动和对照实验见 [Support README](https://github.com/wangyr1116/support-agent#三服务联动演示)。门户已通过 28 项自动化测试，包括 MySQL 并发退款、回滚、幂等重放和模糊工单状态迁移。本地退款仅使用合成测试数据。

## 业务演进

M1 验证“参数校验失败 → 脱敏证据 → 工单 → 幂等建单”：

```text
接入方发送真实校验失败的注册请求
→ FastAPI 生成 request_id，并把脱敏证据写入 MySQL
→ 接入方用 request_id 和问题描述创建工单
→ tickets.request_id 唯一约束保证一次失败最多一张工单
→ 页面和 SQL 均可查回工单与证据
```

M1.5 增加有状态退款沙箱，验证“业务规则失败 → 金额/状态快照 → 工单 → 事务、行锁和幂等”：

```text
接入方发起超额/状态冲突/幂等冲突退款
→ 服务端按数据库当前订单金额校验并保存 business_context
→ 失败 request_id 可继续创建工单
→ 成功退款在同一事务中写退款单、更新累计金额和订单状态
→ 幂等键唯一约束 + 订单行锁保证重放和并发一致性
```

M2 增加“工单 → Support 诊断 → 受控沙箱复测 → 稳定 run_id 回填 → 接入方确认”的跨服务闭环，并新增 `ticket_agent_runs` 处理记录和工单状态机。Support Agent 只通过 HTTP 访问门户，不直连门户 MySQL。

Support 通过 HTTP 调用 `/api/agent/replay-cases/execute`，门户在进程内复用 `create_refund()` 业务函数和 MySQL 事务执行测试，并返回业务断言结果。复测用例需要匹配已启动的 run、关联的失败记录及错误类型；同一运行中的超额退款用例重试使用原测试订单与幂等键。

M1/M1.5 的完整退款教学、时序图和动手实验见
[`docs/M1_5_REFUND_GUIDE.md`](docs/M1_5_REFUND_GUIDE.md)；M2 架构、启动、验收和面试说明见
[`docs/M2_AGENT_WORKFLOW_GUIDE.md`](docs/M2_AGENT_WORKFLOW_GUIDE.md)。

M3 支持主动报障页面 `/report`：用户可仅填写问题描述或业务标识，暂时没有失败请求编号；`submission_key` 保证同一次提交幂等。Support 的 `/m3` 可选择固定 Workflow 或动态 MCP Agent，保存调查证据及处理结果。自动复测仍要求工单绑定有效失败记录。旧数据库升级请执行 `python init_db.py`，该命令保留已有记录并应用增量迁移。对照评测使用独立 `api_portal_test` 数据库。

## 技术栈

- Python 3.13 + FastAPI + Pydantic
- 原生 HTML/CSS/JavaScript，由同一个 FastAPI 服务托管
- MySQL 8，PyMySQL 直连，不使用 ORM
- httpx 验收脚本

## 1. 准备 MySQL

### 方式 A：已有本机 MySQL

确保 MySQL 已启动，然后在项目根目录创建 `.env`：

```powershell
cd D:\llm-learning\api-portal
Copy-Item .env.example .env
notepad .env
```

至少修改：

```env
DB_HOST=127.0.0.1
DB_PORT=3306
DB_USER=root
DB_PASSWORD=你的MySQL密码
DB_NAME=api_portal
APP_PORT=8010
```

### 方式 B：Docker 启动 MySQL

项目提供只包含 MySQL 的 `docker-compose.yml`。Docker 可用时执行：

```powershell
cd D:\llm-learning\api-portal
docker compose up -d mysql
```

此时 `.env` 使用：

```env
DB_HOST=127.0.0.1
DB_PORT=3307
DB_USER=root
DB_PASSWORD=local-only-password
DB_NAME=api_portal
APP_PORT=8010
```

数据保存在 Docker volume `api_portal_mysql_data` 中；`docker compose down` 不会删除数据，`docker compose down -v` 才会删除。

### 方式 C：本机免安装 MySQL（2026-12-17 已实跑）

本轮使用 MySQL 8.4.9 Windows 免安装二进制，端口固定为 `3307`，root 空密码，数据目录放在项目内：

```powershell
cd D:\llm-learning\api-portal
.\scripts\start-local-mysql.ps1
```

如果 `mysqld.exe` 不在默认解压位置，通过参数指定：

```powershell
.\scripts\start-local-mysql.ps1 -Mysqld "D:\path\to\mysqld.exe"
```

脚本首次运行会生成被 `.gitignore` 忽略的 `my-local.ini`、`.mysql-data/` 和 `.mysql-undo/`。MySQL 8.4.9 Windows 免安装版在本机首次启动时出现过 undo 表空间文件误判，脚本只在全新初始化后把初始 undo 文件备份到 `.mysql-undo-init-backup-*`，随后正常启动会重建可用文件；已有数据时不会移动 undo 文件。

对应 `.env`：

```env
DB_HOST=127.0.0.1
DB_PORT=3307
DB_USER=root
DB_PASSWORD=
DB_NAME=api_portal
APP_PORT=8010
```

## 2. 安装依赖并初始化表

本机验证使用系统 Python 3.13.16：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe init_db.py
```

`init_db.py` 会初始化配置的数据库、业务表及工单证据表，并应用增量迁移，可重复执行。首次准备退款沙箱数据请按下文退款演示章节执行初始化步骤；重置脚本会清理退款沙箱数据，请使用专门的演示数据库。

## 3. 启动服务

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

打开：

- 页面：<http://127.0.0.1:8010/>
- Swagger：<http://127.0.0.1:8010/docs>
- 健康检查：<http://127.0.0.1:8010/api/health>

## 4. 页面验收

1. 在“发送测试注册请求”中使用默认请求体：

   ```json
   {"email_address":"demo@example.test"}
   ```

2. 点击“发送请求”，页面显示 HTTP 422 和后端生成的 32 位 `request_id`。
3. 填写问题描述，点击“提交工单”。
4. 右侧工单列表出现新工单；点击工单可查看工单详情和脱敏失败证据。
5. 刷新浏览器后，工单仍可从 MySQL 读回。
6. 点击“填入合法示例”并发送，`{"email":"demo@example.test"}` 返回成功，且失败记录表不新增成功调用。

## 5. 命令行验收

先启动 API，再开一个 PowerShell 窗口：

```powershell
cd D:\llm-learning\api-portal
.\.venv\Scripts\python.exe scripts\verify_m1.py
```

脚本会验证：

- 422、`request_id` 和 MySQL 证据；
- 原始邮箱、请求头和 Pydantic input 不落库；
- 首次建单 201、重复建单 200；
- 8 个并行建单请求只产生一张工单；
- 未知 `request_id` 返回 404；
- 合法请求成功且不写失败表；
- 工单列表、详情和证据 HTTP 接口。

2026-12-17 在本机 MySQL 8.4.9 + Python 3.13.16 上实跑通过：健康检查、422 证据落库、首次建单、连续重复、8 并发幂等、未知 ID 404、成功请求不写失败表、列表/详情/证据接口均为 PASS。验收后还手工执行了关联 SQL，并扫描确认失败证据表中没有测试邮箱明文。

脱敏单元测试不需要 MySQL：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## 6. 亲手运行 SQL

把下面的 `T...` 替换成页面或验收脚本输出的 `ticket_id`：

```sql
SELECT
    t.ticket_id,
    t.request_id,
    t.status,
    f.status_code,
    f.error_code,
    f.error_summary,
    f.observed_fields,
    f.missing_fields,
    f.created_at
FROM tickets AS t
INNER JOIN request_failures AS f
    ON f.request_id = t.request_id
WHERE t.ticket_id = 'T替换为工单ID';
```

按 `request_id` 反查：

```sql
SELECT request_id, method, route, status_code, error_summary,
       observed_fields, missing_fields, created_at
FROM request_failures
WHERE request_id = '替换为request_id';
```

## 7. HTTP 契约

| 方法与路径 | 行为 |
|---|---|
| `POST /api/sandbox/registrations` | 隔离注册校验；错误字段返回 422、`request_id` 和脱敏字段信息；合法请求返回成功且不创建账号 |
| `POST /api/tickets` | 用 `request_id` 和描述建单；未知 ID 返回 404；首次 201，重复 `request_id` 返回原工单和 200 |
| `GET /api/tickets` | 工单列表，包含最近失败状态码和摘要 |
| `GET /api/tickets/{ticket_id}` | 工单详情 |
| `GET /api/tickets/{ticket_id}/failure` | 关联的脱敏失败证据，供 M2 Support Agent 通过 HTTP 读取 |
| `GET /api/health` | API 与 MySQL 连通性检查 |

统一响应信封：成功为 `{"ok": true, "data": ...}`，失败为 `{"ok": false, "error": "..."}`；建单接口额外返回 `created`。

## 8. 表关系与幂等

```text
request_failures.request_id  UNIQUE
tickets.request_id           UNIQUE + FOREIGN KEY
```

一次失败最多对应一张 M1 工单。幂等不只依赖“先 SELECT 再 INSERT”：即使两个请求同时通过查询，数据库唯一键也会让其中一个 INSERT 失败；服务捕获 1062 重复键后查回原工单。其他数据库错误不会被误判为重复建单。

证据入库采用字段白名单。M1 只保存：

- HTTP 方法、路由、状态码；
- 字段位置、Pydantic 错误类型和通用安全描述；
- 白名单字段名 `email`、`email_address`；
- 缺失字段名和生成时间。

不保存完整请求体、邮箱明文、Authorization、Cookie、Token、请求头或 Pydantic 原始 `input`。

## 9. M1.5 退款沙箱快速开始

M1.5 新增 `sandbox_orders`、`refund_requests` 两张表，并给 `request_failures` 增加可空 `business_context` JSON 字段。迁移不会删除 M1 工单和失败记录。

```powershell
cd D:\llm-learning\api-portal

# 1. 启动 MySQL（如果 3307 未监听）
.\scripts\start-local-mysql.ps1

# 2. 迁移旧库；新库也可直接执行 python init_db.py
.\.venv\Scripts\python.exe scripts\migrate_m1_5.py

# 3. 重置退款演示订单（保留 M1 工单和失败证据）
.\.venv\Scripts\python.exe scripts\reset_demo_data.py

# 4. 启动 API
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

固定订单：

| 订单号 | 初始状态 | 总额/已退（分） | 用途 |
|---|---|---:|---|
| `ORDER-PAID-001` | `paid` | 10000 / 0 | 部分退款、全额退款、并发竞争 |
| `ORDER-PARTIAL-001` | `partially_refunded` | 10000 / 3000 | 申请退 8000 分触发超额失败，实际最多可退 7000 分 |
| `ORDER-REFUNDED-001` | `refunded` | 10000 / 10000 | 全额退款后的状态冲突 |
| `ORDER-CLOSED-001` | `closed` | 10000 / 0 | 关闭订单禁止退款 |

退款接口必须传 `Idempotency-Key` 请求头：

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri http://127.0.0.1:8010/api/sandbox/refunds `
  -Headers @{ "Idempotency-Key" = "demo-key-001" } `
  -ContentType "application/json" `
  -Body '{"order_no":"ORDER-PARTIAL-001","amount_minor":8000,"currency":"CNY"}'
```

预期为 HTTP 422，错误码 `REFUND_AMOUNT_EXCEEDED`，响应包含 `request_id` 和 `allowed_refundable_amount_minor=7000`。复制 `request_id` 后可在页面提交工单。

其他接口：

- `GET /api/sandbox/orders`
- `GET /api/sandbox/orders/{order_no}`
- `GET /api/sandbox/orders/{order_no}/refunds`
- `GET /api/sandbox/refunds/{refund_id}`

## 10. M1.5 测试与验收

单元测试不需要 MySQL：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_evidence tests.test_schema_parser tests.test_refund_domain -v
```

集成测试使用独立库 `api_portal_test`，会重建该库测试数据，不会使用开发库：

```powershell
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

真实 HTTP 验收脚本建议启动独立测试服务：

```powershell
# 终端 A
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8011

# 终端 B
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe scripts\verify_m1_5.py --base-url http://127.0.0.1:8011
```

2026-12-18 本机实跑结果：

- 单元/集成测试合计 18 个全部通过；
- M1 `scripts/verify_m1.py` 19 项全部通过；
- M1.5 `scripts/verify_m1_5.py` 25 项全部通过，包含 8 个相同幂等键并发和两笔退款竞争余额；
- 旧开发库迁移前的 3 条工单、3 条失败记录保留；后续 M1 回归新增 1 条，页面演示又新增 1 条退款工单。

按工单查回退款证据：

```sql
SELECT t.ticket_id, t.request_id, t.status,
       f.status_code, f.error_code, f.business_context, f.created_at
FROM tickets AS t
INNER JOIN request_failures AS f ON f.request_id = t.request_id
WHERE t.ticket_id = 'T20261218141452559913eeb4f91b';
```

## 11. M2 Agent 排障闭环

M2 新增：

- `ticket_agent_runs`：以稳定 `run_id` 保存诊断、复测请求/响应、断言和回填结果；
- 工单状态：`submitted → investigating → pending_user_verification → resolved`，接入方验证失败可回到 `investigating`；
- 受控复测 case：超额金额隔离修正、幂等冲突只查询、结果未知时原键重放；
- 接入方确认接口：Agent 复测通过不会自动把工单标记为 `resolved`；
- M2 控制台：<http://127.0.0.1:8010/m2>。

迁移和测试：

```powershell
.\.venv\Scripts\python.exe scripts\migrate_m2.py

$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 终端 A：测试库 HTTP 服务
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8012

# 终端 B：真实 HTTP + Support Workflow + MySQL 验收
$env:DB_NAME="api_portal_test"
$env:RAG_BASE_URL="http://127.0.0.1:9"
.\.venv\Scripts\python.exe scripts\verify_m2_http.py --base-url http://127.0.0.1:8012
```

2026-12-18 本机实跑：门户全量 **23/23** 测试通过；M2 跨服务 HTTP 验收 **18/18** 通过。该验收是隔离合成数据上的功能测试，不是生产级高并发压测，也没有调用真实 LLM。

## 12. 服务边界

门户管理工单、退款沙箱、失败证据和 AgentRun 审计；Support Agent 使用自己的 SQLite 保存排障会话、工具轨迹和回填重试状态。两者通过 HTTP 契约集成，Support 不直接连接门户 MySQL。

Agent 不得自行指定任意 URL/SQL/退款金额/新幂等键，也不得直接修改原工单订单；写复测只能调用门户预定义 case，并由门户完成事务、行锁、幂等和状态校验。

## Docker Compose 完整本地编排

在相邻目录克隆 api-portal、rag-qa-system 和 support-agent（本地目录命名为 `support-agent-ticket-rules`）。在 Portal 根目录运行 `docker compose -f compose.m5.yml config`，再运行 `docker compose -f compose.m5.yml up --build`。本地入口为 18010（门户）、18000（RAG）、18020（Support）。MySQL、Redis、模拟渠道和 Worker 使用内部网络，数据保存在命名卷中。模型首次下载需要网络；需要模型时从当前 shell 注入 `DEEPSEEK_API_KEY`。

当前分库验收见[分库沙箱报告](docs/SPLIT_SANDBOX.md)。[早期单库部署报告](docs/M5_DOCKER_DEPLOYMENT_REPORT.md)保留历史结果。

## 异步退款工单闭环

按 M5 启动门户、模拟渠道、Worker、RAG 和 Support。门户 `/docs` 创建一张测试订单，按上方故障注入示例预设 504，再用同一个幂等键创建退款并调用 `/api/m5/refunds/{refund_id}/submit`（也可由 Worker 消费）。退款进入 unknown 时自动生成 `async_refund` 工单，重复异常归并到同一退款工单。在 Support `/m3` 运行 Workflow 或 Hybrid 查看真实证据，处理中保持 investigating。对原退款执行 `/query` 或由 Worker 查询后，再运行诊断，门户校验终态并进入待确认。门户 `/report` 选择该工单确认结案。Agent 无权发起新退款；当前自动建单针对 unknown 与退款作业死信，正常业务拒绝不自动报警。

跨服务验收脚本位于 Support `scripts/verify_m5_cross_service_trace.py`，独立 MySQL 库已实测 13/13（新增闭环 7/7）。

</details>
