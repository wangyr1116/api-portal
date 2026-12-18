# M2：工单 → Agent/Workflow 诊断 → 受控复测 → 回填确认

> 适用项目：`api-portal`、`support-agent-ticket-rules`、`rag-qa-system`。
> 本轮所有退款、订单和工单均为本地合成测试数据，不接真实支付。

## 1. 这轮到底做成了什么

M2 不是让大模型自由调用退款接口，而是把“技术支持排障”拆成两部分：

- **Agent 擅长的部分**：理解错误码、查询证据、检索 Runbook、组织诊断解释。
- **后端必须固定的部分**：订单余额计算、事务、行锁、幂等、状态机、可执行复测 case、回填幂等和接入方确认。

主链路如下：

```text
接入方退款失败
  → 门户保存脱敏 request_failures 证据并生成 request_id
  → 接入方创建 tickets 工单
  → 支持人员在 Support 工作台打开工单
  → Workflow 通过 HTTP 查询工单、证据、订单、退款历史和 RAG
  → 可选调用 DeepSeek 基于证据生成诊断解释；模型不决定写操作
  → 确定性策略按错误类型选择门户预定义复测 case
  → 门户在隔离测试订单或原幂等语义内执行，并断言数据库状态
  → Support 用稳定 run_id 回填 ticket_agent_runs
  → 工单进入 pending_user_verification
  → 接入方确认 resolved，或验证失败退回 investigating
```

Agent 复测通过不等于工单自动结案。只有接入方调用确认接口并返回 `confirmed`，工单才变成 `resolved`。

## 2. 架构图

```mermaid
flowchart LR
    User[接入方/支持人员] --> Portal[API 门户 FastAPI]
    Portal --> MySQL[(MySQL 8\n业务主数据)]
    Support[Support Agent/Workflow] -->|HTTP only| Portal
    Support --> SQLite[(SQLite\n排障会话/run/回填状态)]
    Support --> RAG[RAG 检索服务]
    RAG --> Docs[本地 Runbook + 外部公开资料]
    MCP[MCP 工具封装] --> Portal
```

职责边界：

| 系统 | 拥有的数据 | 不允许做的事 |
|---|---|---|
| API 门户 | 订单、退款、失败证据、工单、AgentRun、状态机 | 不保存 Agent 会话检查点 |
| Support Agent | `task_id`、工具轨迹、诊断过程、回填重试状态 | 不直连门户 MySQL，不保存退款主数据 |
| RAG | 退款规则、幂等/重试/错误码文档和向量/BM25 索引 | 不执行退款，不决定数据库状态迁移 |
| MySQL | 门户业务一致性、事务、行锁、唯一约束 | 不作为 Support 本地会话库 |
| SQLite | Support 自己的排障 run 和恢复状态 | 不承担退款金额一致性 |

## 3. 退款排障时序图

### 场景 A：超额退款

```mermaid
sequenceDiagram
    participant C as 接入方
    participant P as API 门户
    participant DB as MySQL
    participant S as Support Workflow
    participant R as RAG
    C->>P: POST /api/sandbox/refunds（8000 分）
    P->>DB: 事务内 SELECT ... FOR UPDATE
    DB-->>P: 已退 3000，可退 7000
    P->>DB: 回滚，保存 REFUND_AMOUNT_EXCEEDED 证据
    P-->>C: 422 + request_id
    C->>P: 创建工单
    S->>P: GET 工单/失败证据/订单/退款历史
    S->>R: 检索超额退款 Runbook
    S->>P: POST /agent/replay-cases/execute（固定 case）
    P->>DB: 创建 M2A 隔离订单并执行 7000 分复测
    P-->>S: 复测接口 HTTP 响应 + 数据库断言
    S->>P: 用稳定 run_id finalize
    P->>DB: 保存 ticket_agent_runs，工单转待验证
    C->>P: confirmed / failed
```

关键点：复测不会把原工单订单的 8000 直接改成 7000。修正金额来自失败证据，并且写在独立测试订单上。Support 通过 HTTP 调用门户的复测入口，门户内部调用退款领域函数 `create_refund()` 执行业务事务。该入口校验运行记录、失败证据和用例类型的对应关系。

### 场景 B：幂等键冲突

Workflow 只查询原退款并返回 `blocked`，不生成新的幂等键，不执行新的退款写请求。

### 场景 C：响应结果未知

先按原幂等键查询；查得到成功退款时，用完全相同的订单、金额、币种和键重放。门户返回原 `refund_id`，不新增退款记录。查不到原退款时阻断并转人工，不换新键。

## 4. 数据表关系

```mermaid
erDiagram
    request_failures ||--o{ tickets : "一次失败可建一张工单"
    tickets ||--o{ ticket_agent_runs : "一张工单可有多次诊断 run"
    request_failures ||--o{ ticket_agent_runs : "run 关联 request_id"
    sandbox_orders ||--o{ refund_requests : "order_no"
    tickets {
        string ticket_id PK
        string request_id FK
        string status
    }
    ticket_agent_runs {
        string run_id PK
        string ticket_id FK
        string request_id FK
        string task_id
        string status
        json diagnosis
        json replay_request
        json replay_response
        json assertions
    }
```

M2 迁移：

- `sql/migrations/003_agent_runs.sql`
- `app/db.py: apply_m2_migration()`
- `scripts/migrate_m2.py`

工单状态：

```text
submitted → investigating → pending_user_verification → resolved
                    ↑                    │
                    └──── failed ────────┘
```

`resolved` 后收到迟到的 Agent finalize 时，审计 run 仍保存，但工单不会自动重开。

## 5. 主要代码位置

### API 门户

| 文件 | 关键位置 | 作用 |
|---|---:|---|
| `app/main.py` | `GET /api/tickets` 约 398 行 | 工单状态筛选 |
| `app/main.py` | `POST /api/tickets/{id}/verification` 约 441 行 | 接入方确认/验证失败退回 |
| `app/main.py` | `GET/POST /api/tickets/{id}/agent-runs` 约 455/462 行 | 创建或幂等返回 run |
| `app/main.py` | `POST /api/agent/runs/{run_id}/finalize` 约 486 行 | 稳定 run_id 终态回填 |
| `app/main.py` | `POST /api/agent/replay-cases/execute` 约 519 行 | 受控复测入口 |
| `app/agent_runs.py` | `start_run()` 约 115 行、`finalize_run()` 约 175 行 | run 持久化、重复终态保护、工单迁移 |
| `app/agent_replay.py` | `execute_replay_case()` 约 299 行 | 三类固定 case 和数据库断言 |
| `app/tickets.py` | `list_tickets()` 约 76 行、`verify_ticket()` 约 99 行 | 工单查询和确认状态机 |
| `static/m2.html` | `/m2` | 接入方/支持人员轻量确认控制台 |
| `tests/test_m2_agent_runs.py` | 4 个集成测试 | 隔离复测、重复回填、迟到回调、冲突阻断、未知结果重放 |
| `scripts/verify_m2_http.py` | 18 项断言 | 真实 HTTP + Support Workflow + MySQL 验收 |

### Support Agent

| 文件 | 作用 |
|---|---|
| `portal_client.py` | 唯一门户 HTTP 边界，使用标准库 `urllib`，不连接门户 MySQL |
| `rag_client.py` | RAG HTTP 检索；RAG 不可用时保留门户证据并继续诊断 |
| `m2_policy.py` | 按错误码决定查询、阻断或执行哪个固定 case |
| `m2_llm.py` | 可选真实模型诊断解释层；只读取证据并生成文本，不决定写操作 |
| `m2_store.py` | SQLite `m2_sessions`、`m2_runs`、工具轨迹和回填状态 |
| `m2_workflow.py` | 编排查询、策略、模型解释、受控复测、本地保存和回填重试 |
| `m2_api.py` | `/api/m2/tickets`、`/runs`、`/sessions`、重试回填接口 |
| `m2_mcp_tools.py` / `m2_mcp_server.py` | 粗粒度 MCP 工具封装，不接受任意金额/SQL/URL |
| `static/m2.html` | 支持人员工单列表、证据、工具轨迹、run 和回填重试页面 |
| `test_m2_workflow.py` | 5 个离线 Workflow 测试，使用 Fake Portal，并覆盖模型解释不能改变执行状态 |

### RAG

- `data/local_refund_runbook.md`：本项目自己的错误码、幂等、未知结果、确认边界。
- `data/external_refund_sources.md`：Stripe、IETF 等公开资料和来源链接，明确区分外部规则与本地实现。
- `data/m2_refund_eval_cases.json`：6 条 M2 检索评测。
- `app/settings.py`：把两个新知识库文件加入 `SOURCE_PATHS`。

## 6. 启动步骤

### 6.1 MySQL 与门户

```powershell
cd D:\llm-learning\api-portal
.\scripts\start-local-mysql.ps1
.\.venv\Scripts\python.exe scripts\migrate_m2.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

打开：

- 原 M1/M1.5 页面：<http://127.0.0.1:8010/>
- M2 工单确认台：<http://127.0.0.1:8010/m2>
- Swagger：<http://127.0.0.1:8010/docs>

开发库迁移已在 2026-12-18 执行成功，保留原有工单和退款演示数据。不要在开发库执行 `reset_demo_data.py --all`，除非明确要清空演示数据。

### 6.2 RAG 服务

```powershell
cd D:\llm-learning\rag-qa-system
$env:RAG_CORPUS='refund'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

M2 主链路允许 RAG 暂时不可用：Workflow 会记录 `search_runbook` 失败，但不会丢失门户证据和复测结果。

### 6.3 Support Agent

使用该项目原有 Python 环境；如果需要新建环境：

```powershell
cd D:\llm-learning\support-agent-ticket-rules
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
$env:PORTAL_BASE_URL="http://127.0.0.1:8010"
$env:RAG_BASE_URL="http://127.0.0.1:8000"

# 可选：启用真实模型诊断解释；不配置时自动使用确定性模板。
# 下面从本地 txt 读取，避免把 Key 写进命令历史、README 或 Git。
$keyLine = Get-Content 'D:\llm-learning\rag相关.txt' |
  Where-Object { $_ -match 'deepseek_rag_learning_api_key' } |
  Select-Object -First 1
$env:DEEPSEEK_API_KEY = ($keyLine -split ':', 2)[1].Trim()

.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8020
```

模型解释层使用 `DEEPSEEK_API_KEY`，可选 `DEEPSEEK_MODEL` 指定模型。模型输出不会作为退款金额、幂等键、case 选择或工单状态迁移的权威依据。

打开 Support M2 工作台：<http://127.0.0.1:8020/m2>。

Support 的 SQLite 默认位于：

```text
D:\llm-learning\support-agent-ticket-rules\data\m2_diagnostic_runs.db
```

可用 `M2_DB_PATH` 环境变量改到测试目录。

## 7. 手动演示脚本

1. 在门户 Swagger 或原页面发起超额退款：

   ```http
   POST http://127.0.0.1:8010/api/sandbox/refunds
   Idempotency-Key: demo-m2-001
   Content-Type: application/json

   {
     "order_no": "ORDER-PARTIAL-001",
     "amount_minor": 8000,
     "currency": "CNY"
   }
   ```

2. 复制响应中的 `request_id`，在门户创建工单。
3. 打开 Support M2 页面，选择工单并点击“启动/继续诊断”。
4. 查看失败证据、RAG 引用、工具轨迹、隔离订单复测断言和回填状态。
5. 回到门户 M2 页面，点击“接入方确认已解决”或“验证失败，退回排查”。
6. 刷新 Support 页面，run 和会话仍可从 SQLite 恢复。

## 8. 自动化验收

### 8.1 门户全量测试

```powershell
cd D:\llm-learning\api-portal
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

2026-12-18 加入模型解释层后复跑：**Ran 24 tests ... OK**。

### 8.2 M2 真实 HTTP 跨服务验收

```powershell
# 终端 A
cd D:\llm-learning\api-portal
$env:DB_NAME="api_portal_test"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8012

# 终端 B
cd D:\llm-learning\api-portal
$env:DB_NAME="api_portal_test"
$env:RAG_BASE_URL="http://127.0.0.1:9"

# 可选：从本地 txt 注入 Key，验证真实模型解释；不注入则只验证确定性 Workflow。
$keyLine = Get-Content 'D:\llm-learning\rag相关.txt' |
  Where-Object { $_ -match 'deepseek_rag_learning_api_key' } | Select-Object -First 1
$env:DEEPSEEK_API_KEY = ($keyLine -split ':', 2)[1].Trim()

.\.venv\Scripts\python.exe scripts\verify_m2_http.py --base-url http://127.0.0.1:8012
```

2026-12-18 实际结果：**18 项业务断言 PASS**，并输出 **4 个排障 run 的真实 DeepSeek 诊断轨迹成功**。覆盖 A 超额隔离复测、用户确认失败/再次诊断/确认结案、原订单金额不变；B 幂等冲突阻断；C 未知结果原键重放且不重复退款。

这里的真实模型只负责基于证据生成解释；是否允许复测、调用哪个固定 case、使用什么金额和幂等参数，仍由 `m2_policy`、门户校验和隔离测试数据决定。

该脚本会清空 `api_portal_test`，不能对开发库运行。它是隔离功能验收，不是生产级高并发压测。

### 8.3 Support 测试

```powershell
cd D:\llm-learning\support-agent-ticket-rules
python -m pytest -q
```

2026-12-18 使用临时依赖环境实跑：**11 passed**，其中包含 5 个 M2 Workflow 测试和 6 个历史测试。M2 测试使用 Fake Portal，不访问真实 MySQL；模型解释测试使用 patch，不依赖外网。

### 8.4 RAG 评测

```powershell
cd D:\llm-learning\rag-qa-system
.\.venv\Scripts\python.exe eval_retrieval.py `
  --cases data/m2_refund_eval_cases.json --top-k 5
```

实际结果：Top-5 证据命中率 **6/6 = 100%**。

同时实跑：

- `python test_eval_data.py`：原 9 条开发集、5 条测试集数据校验通过。
- `python test_multi_document.py`：多文档来源映射检查通过。

注意：旧 `data/eval_cases.json` 在默认 `fixed` 切块、Top-3 命令下仍有未命中，评测输出显示部分长证据未落在同一文本块；这是既有切块/证据标注/检索召回问题。M2 没有修改旧检索算法，也不把旧题集表述为全绿。

## 9. 面试问题回答口径

### 9.1 为什么是 Agent + Workflow 混合架构？

Agent 适合理解非结构化工单、选择查询方向、总结证据和检索文档；但退款金额、幂等键、状态迁移和能否写库不能由模型临场决定。Workflow 固定阶段、校验前置条件、保存 run 和处理异常，门户再用事务和唯一约束兜底。这样既有自然语言排障效率，又不会让模型直接制造资金副作用。

### 9.2 MCP 的收益是什么？

MCP 把门户能力包装成有明确参数 schema 的粗粒度工具，例如查工单、查失败证据、查订单、查退款历史和执行固定 case。它的价值是工具边界、复用和未来 Agent 接入标准化；不是“工具越多越高级”。当前 M2 主链路使用确定性 Workflow，并已接入 LLM 诊断解释；MCP server 已封装，但没有让 LLM 自由选择任意写操作。

### 9.3 退款接口超时后为什么不能直接重试？

超时只代表调用方没收到响应，不代表服务端没提交。直接换键重试可能产生第二笔退款。应先查询退款结果，或使用相同幂等键和相同请求参数重放；参数不同会触发幂等冲突。仍无法确认时转人工对账。

外部依据可参考 Stripe 的网络错误处理和幂等文档：

- <https://docs.stripe.com/error-low-level>
- <https://docs.stripe.com/api/idempotent_requests?javascript=false>

### 9.4 两个排障会话如何避免互相覆盖？

`ticket_id` 标识工单，`task_id` 标识一次排障会话，`run_id` 标识一次诊断/复测执行。同一工单可以有多个 `task_id` 和多个 `run_id`。Support SQLite 按 `task_id/run_id` 保存，门户 `ticket_agent_runs` 以 `run_id` 为主键，不使用“工单当前唯一结果”这种容易覆盖历史的设计。

### 9.5 服务间回填失败怎么恢复？

Support 先把诊断结果和 `finalize_payload` 写入本地 SQLite，再调用门户。门户不可用或回填超时时，本地 run 保留为 `callback_status=pending`，错误写入 `callback_error`。恢复后调用：

```http
POST /api/m2/runs/{run_id}/retry-callback
```

门户对相同终态 `run_id` 不重复迁移工单，因此重试是幂等的。当前没有后台定时扫描，需要手动或后续加调度器重试。

### 9.6 MySQL 和 SQLite 职责为什么不同？

MySQL 保存退款金额、订单状态、工单和 AgentRun 审计，需要 InnoDB 事务、行锁、外键和唯一约束。SQLite 保存 Support 自己的会话、工具轨迹和回填队列，强调单机轻量和刷新恢复。Support 不直连门户 MySQL，避免两个服务绕过 HTTP 状态机和权限边界共享表。

### 9.7 如何证明复测真正有效？

不能只断言 HTTP 200。脚本和集成测试会继续查询：

- 订单累计退款金额和状态；
- 退款记录数量和原 `refund_id`；
- 原工单订单金额是否保持不变；
- 相同幂等键是否仍只有一条记录；
- 工单状态和 AgentRun 终态。

### 9.8 Agent 选择测试工具时怎样防止错误操作？

- 不提供任意 SQL、任意 URL、任意金额或任意幂等键工具。
- 写操作只能选择门户白名单 `case_type`。
- 修正金额来自服务端证据/当前余额，而不是模型生成。
- 超额复测使用独立 `M2A...` 订单。
- 幂等冲突 case 只查询；未知结果 case 必须使用原键原参数。
- 门户事务、行锁、唯一约束和状态机是最终兜底。

## 10. 可写进简历的描述

> 实现退款沙箱与技术支持 Agent 排障闭环：基于 FastAPI、MySQL 事务、`SELECT ... FOR UPDATE` 和幂等唯一键保证退款一致性；通过 HTTP 对接 Support Workflow、RAG 与受控复测，使用稳定 `run_id` 实现结果幂等回填、失败重试和工单状态机，并以隔离测试订单与数据库断言验证超额退款、幂等冲突和超时重放场景。

可补充的真实指标：

- 门户 M1/M1.5/M2 共 24 个自动化测试通过；
- M2 真实 HTTP/MySQL 跨服务验收 18 项通过；
- 配置真实 Key 时，4 个 M2 run 完成 DeepSeek 诊断解释联调；
- Support 11 个测试通过；
- 退款 Runbook 检索小样本评测 6/6 命中。

不要写成“生产级高并发系统”“Agent 自动处理所有退款”“接入真实支付”或“LLM 自主决定退款/复测/幂等策略”。准确表述是：真实模型已接入诊断解释层，受控写操作仍由 Workflow 和门户确定性规则保护。

## 11. 当前限制和后续候选

1. M2 已接入真实 LLM 诊断解释，但工具选择和写操作仍是确定性 Workflow/门户规则；MCP 已封装，尚未把完整 LLM tool-call 循环接入 M2 写链路，也不能声称模型自主执行退款。
2. 场景 C 通过测试数据模拟“已提交但响应丢失”，尚未做真实网络故障注入。
3. 回填失败目前提供手动重试接口，没有定时补偿任务和死信队列。
4. 没有接入认证、权限、审计操作人或多用户隔离。
5. 没有 Docker Compose 一键启动三个服务，也没有 Redis/MQ/K8s。
6. RAG M2 评测只有 6 条小样本，不能代表检索准确率或答案准确率。
7. 门户和 Support 均为本地教学项目，不适合直接暴露公网。

## 12. 本轮未执行的动作

- 未提交或推送 GitHub；`api-portal` 当前不是 Git 仓库，另外两个仓库保留原有未提交修改。
- 未删除或重置 Support/RAG 的既有文件和未跟踪资料。
- 未接入真实支付或生产部署；已使用本地 txt 中的 Key 完成 DeepSeek 诊断解释联调，Key 未写入仓库。
