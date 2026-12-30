# 退款故障实验

## 在运行中的 Compose 沙箱预设一笔退款

升级后先用 docker compose -f compose.m5.yml up -d --build 运行初始化迁移。以下命令在 api-portal 目录执行。用未使用过的幂等键登记计划，再用同一个键提交正常退款。不要把故障参数传给商家 API。

~~~powershell
docker compose -f compose.m5.yml exec -T channel python -m app.channel_faults demo-combo-01 --response 504 --webhook lost_ack --attempts 1
~~~

渠道先受理，向商家返回 504。结算完成后投递签名通知，第一次收到 HTTP 200 后主动丢弃确认，沿用同一事件号重试。商家可能已经从查单或回调得到终态。核查通知尝试数、商家事件数和最终金额，不能只看 HTTP 状态码。

| 参数 | 行为 |
|---|---|
| --outcome | success 默认成功、failure 异步失败、reject 立即拒绝、hold 保持处理中 |
| --response 504 | 首次受理后模拟网关超时，不能与 reject 组合 |
| --delay-ms | 提交渠道记录后延迟首个响应，0 至 15000 毫秒 |
| --webhook-delay-ms | 首次通知延后 0 至 60000 毫秒，通过队列到期时间调度 |
| --webhook fail 或 lost_ack | 前者发送前模拟连接失败，后者收到 200 后丢弃确认。用 --attempts 指定前 1 至 8 次领取，8 次全部失败会进入死信 |
| --ttl 或 --clear | 未受理的计划默认 600 秒过期，或按键清除。受理时消费一次并固化到渠道记录。hold 没有终态通知 |

## 一键回放与独立评分

使用可创建临时库的本机测试 MySQL 和已安装 Portal 依赖的 Python。脚本每次创建随机单库，手动推进结算与通知，使用本机 HTTP 和真实 MySQL。建议使用一次性 MySQL 容器，脚本不会删除数据库。分库联调由 verify_m5_docker_compose.py 单独验证。输出路径必须是新目录。

~~~powershell
$env:DB_PORT = '3307'
$run = "../tmp/refund-" + [guid]::NewGuid().ToString("N")
python scripts/run_fault_suite.py $run
$evalScript = "../support-agent-ticket-rules/scripts/eval_fault_suite.py"
python $evalScript diagnose "$run/inputs/tickets.json" "$run/predictions.json"
python $evalScript score "$run/predictions.json" "$run/private/oracle.json"
~~~

| 场景 | 验证重点 |
|---|---|
| 渠道已受理但客户端超时、测试端口未转发 | 商家侧选定证据相同，渠道分别有一条和零条记录。同键恢复后仅一笔结算 |
| 504 加回调延迟 | 主动查单先成功，迟到通知不重复结算 |
| 504 加首次投递失败 | 第一次没有商家回调事件，重试成功 |
| 504 加首次确认丢失 | 第一次已有商家事件，重复通知仅一笔结算 |
| 504 加异步失败 | 明确失败后释放预占 |
| 504 加持续处理中 | 未确认终态，保留预占 |

共七个场景，前后各一份快照，两组重试另取中间快照。只把 inputs 交给诊断端。private 保存真值和原始对照组，文件分目录不等于操作系统权限隔离。重放使用固定检索结果和脚本化模型替身，无外部模型调用。评分检查证据充分性、终态处理、是否建议复测及是否误触发 Agent。快照来自相同退款的不同阶段，不能当作独立留出样本或根因定位准确率。

事务回滚、签名错误、租约过期、查单与通知并发继续用 scripts/verify_channel_delivery.py 做专项验证。未转发场景需要独立监听端口，只在实验脚本中触发。
