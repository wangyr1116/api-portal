## 分库版验收

Compose 默认项目名为 support-m5-split。商家和模拟支付渠道共用一个 MySQL 8.4 实例，分别使用 api_portal_m5 和 payment_channel_m5 两个库。仅初始化服务负责建表和分配权限。商家 Worker 使用 --skip-init，运行时只做业务读写。渠道的退款表、通知表、故障计划表只允许渠道账号读写（管理员除外）。数据库实例故障仍会同时影响双方。示例账号和默认签名配置仅供本机合成数据使用。

新项目名会创建独立数据卷。旧版单库数据不会自动迁移，初始化遇到旧渠道表会停止。不要把有在途退款的旧库直接切换到空渠道库。单独运行 python init_db.py 依然是兼容单库模式，不能据此验证分库。

### 复现

将三个仓库按 README 放在同一父目录。确保旧版服务未占用端口。在 api-portal 运行以下 PowerShell 命令。首次启动需要准备检索模型。验收使用固定 Workflow，无需大模型密钥。

~~~powershell
docker compose -f compose.m5.yml up -d --build
python scripts/verify_m5_docker_compose.py pre
docker compose -f compose.m5.yml down
docker compose -f compose.m5.yml up -d
python scripts/verify_m5_docker_compose.py post
~~~

### 本次观察

- 使用已有的分库测试卷升级迁移和本地缓存的 RAG 镜像、检索模型。业务检查 18/18，保留数据卷重建容器后 11/11。见 [逐项结果](split_checks.json)。
- 商家、商家 Worker、渠道分别用服务自身账号读本方表成功，跨库读对方表均被拒绝。只有验收脚本以管理员身份比对双方事件。
- 模拟渠道受理后返回 504。商家保留 3000 分预占并建单。查单和回调同时开启，渠道首次收到回调确认后模拟确认丢失，同一事件投递两次，商家仅保留一条验签成功的事件记录。预占最终为零，累计退款 3000 分。该用例没有单独证明回调先到的路径。
- Support 通过 Portal 和 RAG 获取证据，工单经确认结案。重建后检索、诊断记录、终态、回调事件均可核验。此实验不衡量真实资金清结算、吞吐或大模型收益。
