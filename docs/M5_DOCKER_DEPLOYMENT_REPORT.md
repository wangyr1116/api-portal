# M5 Docker Compose 多服务部署与恢复验收报告

验收时间：2026-12-20 18:11–18:12（北京时间）

## 1. 验收结论

Docker Compose 全服务构建、启动、业务冒烟、容器删除重建和命名卷恢复均已实际执行通过：

- 重启前业务冒烟：**14/14 PASS**
- `docker compose down` 后重新 `up -d` 的数据恢复冒烟：**7/7 PASS**
- Compose 静态配置校验：`docker compose config --quiet` 通过
- 最终 8 个服务/初始化任务均按预期运行或成功退出：MySQL、Redis、RAG、Portal、Channel、Worker、Support、Init。

本次验证的是**单机 Docker Compose 部署与卷持久化**，不等同于 Kubernetes、多机高可用、生产监控告警或压测。

## 2. 部署组成

Compose 文件：[`../compose.m5.yml`](../compose.m5.yml)

| 服务 | 作用 | 宿主机访问 |
|---|---|---|
| MySQL 8.4 | Portal 资金、退款、任务、工单和 Agent Run 数据 | 仅容器网络 `mysql:3306` |
| Redis 7 Alpine | RAG 检索结果缓存 | 仅容器网络 `redis:6379` |
| Init | 幂等初始化 M1–M5 数据库表 | 一次性任务，成功退出 |
| Channel | 模拟支付渠道 | 仅容器网络 `channel:8022` |
| Portal | 退款、Webhook、查询、对账、工单和 Agent 回调 API | `127.0.0.1:18010` |
| Worker | Outbox/异步退款任务领取与重试 | 无端口 |
| RAG | 动态知识库、混合检索和 Redis 缓存 | `127.0.0.1:18000` |
| Support | Workflow/混合诊断、MCP 工具边界和诊断会话 | `127.0.0.1:18020` |

命名卷：

- `support-m5_mysql_data`：MySQL 数据
- `support-m5_rag_data`：RAG SQLite 知识库
- `support-m5_support_data`：Support SQLite 诊断会话/任务数据
- `support-m5_model_data`：Embedding/Reranker 模型缓存

恢复验证使用 `docker compose down` 后重新 `up -d`，**没有使用 `down -v`**，因此容器可删除重建，但命名卷保留。

## 3. 实际业务链路样本

本轮最终复跑样本：

- run_id：`20261220181140-43e70a78`
- RAG 文档：`doc_b837cc6f9026b6d6`
- 订单号：`D2026122018114043e70a78`
- 退款单：`M5R20261220101142867106316c1af0`
- 异常工单：`T2026122010114451747261bb3be4`
- Support Workflow Run：`m3run-7e17eaf1614048939dfc05fcdca9e19d`

链路结果：

1. RAG 动态写入带唯一标记的知识文档，写入后可立即检索，Redis 中出现检索缓存键。
2. Portal 创建 8000 分订单和 3000 分退款；Worker 异步调用模拟渠道。
3. 模拟渠道返回网关超时，退款进入 `unknown`，并在同一业务语义下创建异常工单。
4. 主动查询原退款单，渠道返回成功，退款结算为 `succeeded`；订单预占金额归零、累计结算 3000 分。
5. Support 容器通过 Docker 网络访问 Portal，固定 Workflow 调用 RAG 检索并获得新知识文档引用，诊断回调同步到 Portal。
6. 退款处于终态且诊断为 query-only 后，工单进入 `pending_user_verification`。
7. 接入方显式确认后，工单才变为 `resolved`；Agent/Workflow 没有自动结案。
8. 删除并重建全部容器后，MySQL 退款终态、工单 resolved 状态、RAG 文档/索引、Support 诊断 Run 均仍可查询；Redis 缓存允许重建后重新预热。

## 4. 验收命令与材料

在仓库根目录执行：

```powershell
docker compose -f compose.m5.yml config --quiet
docker compose -f compose.m5.yml up -d
python scripts/verify_m5_docker_compose.py pre
docker compose -f compose.m5.yml down
docker volume ls --filter name=support-m5
docker compose -f compose.m5.yml up -d
python scripts/verify_m5_docker_compose.py post
```

新版复跑脚本默认将 JSON 与状态文件写入已忽略的 `data/m5_docker_acceptance/`，可用 `--output-dir` 指定独立目录。以下原始验收 JSON 保存在 `docs/m5_docker_acceptance/`，完整历史运行日志另存于本地交付包。归档证据包括：

- [`m5_docker_acceptance/docker_compose_smoke_pre.json`](m5_docker_acceptance/docker_compose_smoke_pre.json)：重启前 14 项检查明细。
- [`m5_docker_acceptance/docker_compose_smoke_post.json`](m5_docker_acceptance/docker_compose_smoke_post.json)：重建恢复后 7 项检查明细。
- `docker_smoke_pre.log` / `docker_smoke_post.log`：控制台输出。
- `docker_restart_recovery.log`：down、卷保留、up 和容器状态。
- `docker_compose_ps.txt`：最终容器状态。
- `docker_compose_logs.log`：全服务日志。
- `docker_environment.txt`：Docker/Compose/WSL/镜像信息。
- [`../compose.m5.yml`](../compose.m5.yml)：本轮使用的 Compose 配置。
- [`../scripts/verify_m5_docker_compose.py`](../scripts/verify_m5_docker_compose.py)：可复跑的黑盒验收脚本。
- [`m5_docker_acceptance/acceptance_summary.json`](m5_docker_acceptance/acceptance_summary.json)：检查项汇总。

## 5. 可写入简历的表述

只有在本轮实际通过后，才建议加入如下一条（保持简短）：

> 使用 Docker Compose 编排 MySQL、Redis、RAG、退款服务、Worker、模拟渠道与诊断服务，通过健康检查、命名卷持久化及容器重建后的退款/工单/知识库恢复冒烟验证多服务部署。

不建议写成“实现高可用集群”“基于 K8s 的生产部署”或“完成 CI/CD”，因为本轮没有验证这些能力。

## 6. 面试官可能追问

1. **为什么用 Compose，而不是 K8s？**  
   当前项目是单机多服务沙箱，Compose 足以验证服务发现、环境变量、依赖顺序、健康检查和卷持久化；K8s 的调度、副本、滚动发布和故障转移没有真实集群需求支撑。

2. **`down` 和 `restart` 有什么区别？**  
   `restart` 只重启容器进程，容器层仍在；本轮额外执行 `down/up` 删除并重建容器，更能证明数据来自命名卷而不是容器可写层。

3. **Init 服务每次启动会不会重复建表或覆盖数据？**  
   初始化脚本使用幂等 DDL/初始化逻辑，只负责建表和基础数据准备；业务数据放在 MySQL 命名卷，重建容器不删除卷。

4. **Redis 数据丢了怎么办？**  
   当前 Redis 只承担 RAG 只读检索缓存，不是资金状态或任务队列的唯一存储；缓存未命中后回源 SQLite/检索链路并重新写入即可。Portal 的任务可靠性由 MySQL Outbox/任务表保证。

5. **容器之间如何通信？**  
   Compose 自定义网络内使用服务名访问，例如 `mysql:3306`、`redis:6379`、`portal:8010`、`rag:8000`；只把验收需要的 RAG/Portal/Support 端口绑定到本机回环地址。

6. **退款超时为什么不能直接重试或改幂等键？**  
   超时只代表调用方没收到响应，不代表渠道未受理。必须保留原退款单和幂等键，通过查询、Webhook 或对账确认终态，避免重复退款。

7. **Agent 在闭环里能做什么、不能做什么？**  
   Agent/Workflow 可以查询退款、订单、任务和知识库并生成诊断证据，但不直接执行退款写操作；退款恢复由原 Worker、查询和对账逻辑负责，工单 resolved 必须由接入方显式确认。

8. **为什么 RAG 镜像较大？**  
   本地检索依赖包含模型推理和向量检索库，默认依赖中带入了较大的运行时包；本轮以先完成真实容器验收为目标，没有临时更换锁文件或声称完成 CPU 精简镜像优化。后续若要优化构建时间，可单独做 CPU 依赖裁剪和镜像分层缓存。

## 7. 简历表述边界

可表述为“使用 Docker Compose 编排 MySQL、Redis、RAG、退款服务、Worker、模拟渠道与诊断服务，并验证容器重建后的退款、工单、诊断记录和知识库恢复”。

不应写成 K8s 集群、CI/CD、生产高可用、真实支付流量或外部消息队列；当前 Portal 的任务可靠性来自 MySQL Transactional Outbox/任务表，Redis 仅承担 RAG 检索缓存。
