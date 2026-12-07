# DaraOS Harness 试用部署

从仓库根目录使用 `docker-compose.harness.yml`。默认启动一个 PostgreSQL、一个 API、前台和后台 Worker 各一个、一个 Scheduler、一个受限解析执行器，以及工作台入口。API 和 PostgreSQL 只在容器网络内可达。宿主机使用 `http://127.0.0.1:8088/harness.html`，入口转发 `/api/harness/*`，其余 API 路径返回 404。

## 配置和启动

为试用与测试分别指定 Compose project name、配置目录、数据目录、状态目录和数据库口令。状态目录下的 `artifacts` 与 `versions` 目录应可由容器 UID 10000 写入。数据源与配置在计算容器中只读。所有运行角色使用相同的容器路径。

| Compose 变量 | 内容 |
| --- | --- |
| `HARNESS_PG_PASSWORD` | PostgreSQL 随机口令，使用可直接放进 URI 的字符 |
| `HARNESS_PILOT_CONFIG` | 绝对路径，包含 `policy.yaml` 和 `model.yaml` |
| `HARNESS_PILOT_DATA` | 绝对路径，包含按用户分开的初始数据文件，容器内对应 `/data` |
| `HARNESS_PILOT_STATE` | 独立的持久化目录，包含 `artifacts` 与 `versions` |
| `HARNESS_MODEL_ENV` | Worker 凭据文件的绝对路径，字段名由 `model.yaml` 的 `api_key_env` 指定 |
| `HARNESS_INGRESS_PORT` | 回环入口端口，默认 `8088` |

`policy.yaml` 的 `tokens` 为每个身份配置令牌 SHA-256、`scope_id` 与 `actor_id`。用户在浏览器输入自己的原始令牌。为同一用户的 Main 和 Proactive 分别授予 `/data/<该用户的目录>` 与 `/state/versions/<scope 的 SHA-256 前 24 个小写十六进制字符>` 的读取权限。

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml up -d --build
docker compose -p daraos-pilot -f docker-compose.harness.yml ps
```

迁移服务会先验证数据库可用并升级 schema。共享试用通过内网 HTTPS 代理或 SSH 端口转发连接回环入口。浏览器开发使用 `cd web && npm run dev:harness`，开发代理指向本机独立 API 的 8090 端口。

## 运行和止损

- 默认每个运行进程最多 3 个 PG 连接。四个常规进程共可占用 12 个连接，解析执行器再单独使用至多 2 个。通过 `HARNESS_DB_POOL_SIZE` 和 `HARNESS_DB_MAX_OVERFLOW` 调整。
- Worker 各自有 2 GiB cgroup 内存上限及自动重启。试用配置的两个 Worker 通过受限解析执行器串行启动解析容器。SQL 带 Linux seccomp 网络限制和 DuckDB 512 MB 内存配置。数据文件上限为 500 MiB。查询和复算的进程截止时间上限为 120 秒，任务截止时间更短时按任务截止时间结束。
- Linux SQL 子进程依赖 `libseccomp2` 提供的 `libseccomp.so.2`。`docker/harness/Dockerfile` 已在运行镜像安装该包。自建运行环境也需安装，库缺失时 SQL 执行报出依赖错误。
- 引擎内存错误从任务错误或工具轨迹读取。进程被内核杀死时用 `docker inspect` 的 `State.OOMKilled`、容器退出日志和宿主机 OOM 记录核对。
- 模型并发及每日 token 上限分别由 `HARNESS_MODEL_MAX_CONCURRENT_CALLS`、`HARNESS_SCOPE_DAILY_MODEL_TOKENS` 和 `HARNESS_GLOBAL_DAILY_MODEL_TOKENS` 配置。每日窗口按 UTC 计算。调用前预留，完成后在同一 usage 账本结算。调用已发出时按实际计量或保守预留额结算。
- 工作台可暂停单个订阅或当前 scope。部署全局暂停和恢复使用以下命令。恢复后 Scheduler 会重新处理已登记的延迟事件，Worker 会继续领取已排队任务。

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml exec api /opt/harness/.venv/bin/python -m harness.control pause
docker compose -p daraos-pilot -f docker-compose.harness.yml exec api /opt/harness/.venv/bin/python -m harness.control resume
```

暂停和恢复写入 `events` 表的 `harness:operations` scope，事件来源为 `harness:pause`。运行时按 `subject_ref` 分别读取 `global`、`scope:<id>` 和 `subscription:<id>` 最后一个 `seq` 的状态。试用环境默认保留控制历史。需要裁剪时，先在维护窗口停止写入并备份，再按审计留存期限清理每个键较旧的控制事件，始终保留该键最新一条暂停或恢复记录，并保留事件序列。恢复服务后通过工作台运行状态核对各级开关。

## PostgreSQL 和引用文件备份

在维护窗口内先暂停全局新工作，等待在途任务停止，再停止入口、API、两个 Worker 和 Scheduler，保持 PG 运行。用 `pg_dump -Fc` 导出数据库，同时归档状态目录下的 `artifacts` 和 `versions`，保存配置和预置数据的版本记录与各备份的 SHA-256。

默认的文件密钥 `artifacts/.inbox-cursor-key` 随下方命令打入 `harness-files.tar.gz`。按凭据保护该归档，限制读取权限，并加密存储和传输。

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml stop ingress api foreground background scheduler parser
docker compose -p daraos-pilot -f docker-compose.harness.yml exec -T postgres pg_dump -U harness -Fc harness > harness.dump
docker compose -p daraos-pilot -f docker-compose.harness.yml run --rm -T --no-deps --entrypoint tar api -C /state -czf - artifacts versions > harness-files.tar.gz
```

在独立的空恢复库和独立状态目录使用 `pg_restore` 与归档，并按上述容器路径挂载。恢复检查至少包括打开一个已完成 Main 产物、读取一条历史订阅结果和复算一次新版文件。检查通过后再恢复试用流量。正常试用期间保留全部已登记版本和可追溯产物。清理孤儿文件前先停写并比对版本事件与产物表中的引用，保留一份已验收的恢复副本。

## W6 解析执行器

Compose 默认启用解析控制器 `parser`。前后台 Worker 通过专用 Unix socket 请求 `connect`、`query` 或 `profile`，包括核验时的 profile 重放。socket 为 `root:10000`、`0660`，执行请求通过 `SO_PEERCRED` 校验对端 UID 为 10000。`ready` 探针仅返回配置的镜像名，Worker 启动时核对该名称和通道可用性。未配置 `DARAOS_HARNESS_SQL_CONTAINER_IMAGE` 的本机运行走子进程路径。

只有控制器挂载 Docker socket。控制器启动时将配置的镜像引用解析为本机镜像 ID，本进程始终按该 ID 串行创建临时作业。下一次启动时，可变 tag 可能解析到不同的 ID。Worker 的握手保证限于配置名称匹配，发布 digest 由部署方核验。正式部署可将经核验的发布镜像预先拉到该 daemon，以 `仓库@sha256:摘要` 设置 `HARNESS_RUNTIME_IMAGE`，并使用 `--no-build` 启动。

控制器核对请求的 scope、task、当前 attempt 及实时策略。普通解析以该任务登记的 action 和来源记录为依据，Watch 复算以入队冻结的来源、已核验的基线及仍有效的订阅为依据。`HARNESS_PILOT_DATA` 和 `HARNESS_PILOT_STATE/versions` 分别只读挂载至控制器的 `/data` 和 `/state/versions`。控制器从这两处批准的根开始逐级打开规范路径，拒绝符号链接，只复制常规文件。复制时计算 SHA-256，有登记版本或回执等提供预期摘要时再与之比对。登记 DuckDB 文件前先保存已 checkpoint 的快照。

控制器将核准的单文件副本写入独立的 `HARNESS_PILOT_STATE/parse-staging`，把请求路径改映射到 `/inputs/...`，并向临时作业逐文件只读挂载。作业因此只获得本次请求的输入副本，与 Worker 和控制器使用的目录挂载分开。临时作业以 UID/GID 10000 运行，禁用 Docker 网络，根文件系统只读，禁止新增权限和 capabilities，限制为 1 CPU、1792 MiB 内存及等额 memory+swap 上限、最多 64 PID 和 640 MiB 私有 `/tmp`。部署使用 Docker daemon 能直接访问的 Linux 绝对目录，调整路径时须同时维持副本所在的物理目录映射。

每个部署使用自己的 staging 目录和 socket。启动时执行器先独占锁定 staging，再核对有所有权标记的目录、Docker 作业及实际挂载。已确认无作业使用的副本在监听前清理。仍使用副本的本部署旧作业最多有 120 秒完成，期满后执行器重新核对容器身份、所有权和挂载，再终止该作业并回收副本。新解析请求等候回收，维持单槽位运行。无法确认归属的目录和升级前无标记的旧目录由运维在维护窗口核对后处理。

排查时从任务轨迹取工具结果引用，打开对应结果查询 `parser_oom`（Docker 报 OOM kill）、`deadline_exceeded`（解析超时）、`limits_exceeded`（引擎内存限制）和 `tool_error`（执行器停止及退出码）。`parser` 日志里的 `parser-metrics` 记录操作类型和临时容器 cgroup v2 内存峰值。

## W6 复现容量

### 五人灰度实测

**默认 Compose 在 4 vCPU / 8 GiB 下未通过冻结的五人负载，未放行该负载灰度。** 实测代码 SHA 为 `59b142f6ccbe0fbeb06b85f719281bd4e08e5d06`。实验覆盖 5 个 scope，每个 scope 两个 Watch 订阅，12 轮共上传 60 次数据修订版。

前台任务 65/65 完成。120 个预期后台检查中，88 个进入执行，另外 32 个被现有 `source_revision_superseded` 策略在准入阶段跳过。已准入的 153/153 个任务全部成功。

| 指标 | 冻结门槛 | 实测 |
| --- | --- | --- |
| 前台排队 P95 | ≤ 5 秒 | **42.83 秒** |
| 后台排队 P95 | ≤ 30 秒 | **88.72 秒** |
| 整机可用内存最低余量 | ≥ 20% | 80.24% |
| PG 普通连接最小余量 | ≥ 20% 且 ≥ 10 个 | 91.75%，89 个 |
| 正常负载 OOM | 0 次 | 内核和 Docker 均为 0 次 |

默认配置的前台和后台各有一个 Worker，每个 Worker 逐个执行任务。两侧共享的解析执行器同时只运行一个解析容器。在这次同批到达的负载中，两个队列均超过排队门槛，部分后台检查等待准入时已被更新版本替代。调整 Worker 并行度、解析并发或使用更高规格，都须沿用现有版本准入策略、相同负载和冻结门槛独立复测。

### 复现步骤

在专用、同一 4 vCPU / 8 GiB Linux 客体内运行 Docker daemon、Compose 服务及测量脚本。按项目名隔离数据库、模型桩、配置、状态和数据。脚本使用生成的数据和固定的本地 HTTP 模型应答，通过正式 API 和 Worker 提交任务，持续复算并提取 PostgreSQL 的运行时间。

```sh
python scripts/harness/w6_capacity.py prepare /srv/w6-trial
docker compose --env-file /srv/w6-trial/compose.env -p w6-capacity \
  -f docker-compose.harness.yml -f /srv/w6-trial/compose.json \
  up -d --build --wait api scheduler foreground background capacity-model
python scripts/harness/w6_capacity.py run /srv/w6-trial --project w6-capacity \
  --output /srv/w6-trial-report.json
```

预设是五个 scope、每人一条前台分析及两个 Watch 订阅，每 60 秒上传修订版，连续 12 分钟，初始 CSV 每份 50,000 行。脚本另外等待预热和最多 180 秒排空。前台和后台排队时间以 `task_created` 事件的运行时时间为起点，以首个 `attempts.started_at` 为终点。上传入口同步准入，Scheduler 重试延期任务的触发到排队时间另报。本负载不安排 cron。样本、未完成任务、零失败要求和固定容量通过线由 JSON 报告给出。整机内存用 `/proc/meminfo`，固定容器峰值取 Docker 周期采样，临时解析容器峰值取 cgroup 计数。PG 普通连接余量以连接配置扣除保留连接，再减去采样到的客户端连接数。OOM 用客体内核计数和 Docker 事件核对。

定向 Compose 冒烟走同样的启动命令。准备空目录时指定 `--users 1 --rows 100`，运行时加 `--smoke --seconds 3 --interval 12 --subscriptions 1`。证据包括 V2 上传、针对上传字节的连接与查询、profile 和重放、Watch 复算。容量使用测试机上新建的目录与 Compose project。
