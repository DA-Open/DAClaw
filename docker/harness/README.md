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

`policy.yaml` 的 `tokens` 为每个身份配置令牌 SHA-256、`scope_id` 与 `actor_id`。用户在浏览器输入自己的原始令牌。为同一用户的 Main 和 Proactive 分别授予 `/data/<该用户的目录>` 与 `/state/versions/<scope 的 SHA-256 前 24 个小写十六进制字符>` 的读取权限。私有附件及其派生表都保存在该 scope 版本目录内的 `private-uploads/<actor 散列>/` 下。

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml up -d --build
docker compose -p daraos-pilot -f docker-compose.harness.yml ps
```

### Database head

部署前用 `PYTHONPATH=src python -m harness.storage.migrate heads` 核对当前代码唯一的迁移目标，升级后与数据库 `alembic_version` 表比对。Compose 的 `migrate` 服务执行 `upgrade`，默认升级到当前 head，完成后 API 和 Worker 才启动。

`0030` 引入独立的正式评测表，`0031` 为论文待发内容记录账号的记忆授权代次。升级或回退前先暂停个性化调度，核对在途发送回执并备份数据库。旧执行器不识别新的代次，回退后先保持个性化投递暂停。

共享试用通过内网 HTTPS 代理或 SSH 端口转发连接回环入口。浏览器开发使用 `cd web && npm run dev:harness`，开发代理指向本机独立 API 的 8090 端口。

### Score import

网页版「科研 → 评测」仅展示当前账号可读的成绩。管理员可在有相同源码与依赖的环境中导入用户选定的终态 `score.json`。先核实归属，再指定真实的 `scope_id` 与 `actor_id`。文件未经签名，不能充当独立审计证明。导入不会上传题库、对话和过程文件。

```sh
# Run from the checkout with the Harness environment activated.
export DARA_EVAL_SCORE_DIRECTORY=/srv/dara/private-scores
PYTHONPATH=src:. python -m scripts.harness.import_evaluation_scores \
  --scope "$SCOPE_ID" --actor "$ACTOR_ID" /path/to/batch/score.json
```

目录需预先创建。导入时以 API 运行账号或相同 UID 写入私有文件，确保该账号可读。单账号上限为 1000 条且归档不超过 1 MiB。导入脚本在源码中运行。重复导入同一条成绩会去重，同一编号出现不同内容时拒绝整次更新。Compose 可加一个覆盖文件，仅给 `api` 挂载只读归档。

```yaml
services:
  api:
    environment:
      DARA_EVAL_SCORE_DIRECTORY: /private-scores
    volumes:
      - /srv/dara/private-scores:/private-scores:ro
```

使用 `docker compose -f docker-compose.harness.yml -f scores.yml config --quiet` 检查合并后的配置。启用前核对导入文件归属和读取权限。不同账号分开导入，关闭展示时移除这段挂载和环境变量。网页不提供发起评测或上传归档的接口。

### 项目设备配对与凭据

设备功能默认关闭。未启用 `local_devices` 时不挂载设备管理路由。启用后还要核对所在范围的 Main 授权与项目归属。没有已配对设备时，设备列表为空，未登记、已撤销或过期的凭据无法使用设备接口。

配对码有效期 5 分钟，仅能兑换一次。服务端只保存配对码和设备令牌的 SHA-256 摘要。设备令牌在兑换成功时返回，CLI 会把令牌原文保存到本机 `--state` 文件，请将该文件和所在目录限制为仅本人可读写。令牌有效期 30 天，无自动续期。轮换时撤销旧设备，使用新的状态文件重新配对，再确认目录授权。

## 设备可信 HTTPS 入口

Compose 通过原 `/api/harness` 前缀提供配对管理、设备列表与撤销、项目目录确认与撤回、同步管理、留题查询与取消、导出来源及回执等现有接口。入口只放行相应 method 和路径，实际可用性仍由后端按 scope 功能开关、用户凭据和资源归属判断。默认保留 `http://127.0.0.1:8088/harness.html` 网页入口。Compose 设备凭据请求通过 HTTPS；独立 API 的同机回环 HTTP 试用（例如 `http://127.0.0.1:8090`）仍可用。

为容器部署启用设备端入口时，使用同一个 Nginx 的可选 TLS 端口。把证书链和私钥分别保存为 `fullchain.pem` 与 `privkey.pem`，放在与代码、数据和配置分开的受限目录。证书 SAN 需覆盖设备使用的 DNS 名或 IP，证书链应由设备 CLI 本身信任。TLS 文件只在运行时以只读方式挂载。

```sh
export HARNESS_TLS_CERT_DIR=/absolute/path/to/tls
export HARNESS_TLS_PORT=8443
docker compose -p daraos-pilot -f docker-compose.harness.yml -f docker-compose.harness-tls.yml up -d --build
python -m harness.device_cli --state /private/device.json pair --server https://DEVICE_DNS:8443/api/harness
```

HTTPS 端口默认只发布到宿主机 `127.0.0.1`。API 和 ingress 使用专用 Compose 网络，API 只信任该网络上的 ingress 固定地址，Nginx 按实际连接覆盖转发协议和地址。网段冲突时一并修改 `HARNESS_TLS_SUBNET`、`HARNESS_TLS_DYNAMIC_RANGE` 和 `HARNESS_TLS_INGRESS_IP`，默认依次为 `10.216.157.0/28`、`10.216.157.0/29`、`10.216.157.14`。固定地址应处于专用网段内及动态分配范围外。测试内部 CA 时可在独立客户端容器中配置信任，保持证书链和主机名验证。

正式远程接入可将 `HARNESS_TLS_BIND_IP` 设置为授权设备可达的私网接口，并验证 DNS、端口、证书续期与信任、反向代理拓扑及启用 scope 的完整旅程。基础 HTTP 监听仍绑定回环。固定作业默认关闭。启用 `features.<scope>.device_fixed_jobs` 前，需升级前台 Worker 和解析器，配置该 scope 的设备、表同步及工具权限，再走配对、目录确认、同步、作业和撤销。具体命令见 [Harness 设备作业说明](../../src/harness/README.md#paired-device-csv-column-counts)。

停用 TLS 时，使用原 Compose 文件在同一个 project 上重建 `api` 和 `ingress`，保留数据库和状态卷。

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml up -d --force-recreate api ingress
```

## 运行和止损

- 默认每个运行进程最多 3 个 PG 连接。四个常规进程共可占用 12 个连接，解析执行器再单独使用至多 2 个。通过 `HARNESS_DB_POOL_SIZE` 和 `HARNESS_DB_MAX_OVERFLOW` 调整。
- Worker 默认各有 2 GiB cgroup 内存上限及自动重启。前、后台共用解析执行器，默认共一个解析槽。SQL 带 Linux seccomp 网络限制和 DuckDB 512 MB 内存配置。数据文件上限为 500 MiB。查询和复算的进程截止时间上限为 120 秒，任务截止时间更短时按任务截止时间结束。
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

## 受限解析与转换执行器

Compose 默认启用解析控制器 `parser`。前后台 Worker 通过专用 Unix socket 请求 `connect`、`query`、`profile` 或 `transform`，包括核验时的 profile 重放。socket 为 `root:10000`、`0660`，执行请求通过 `SO_PEERCRED` 校验对端 UID 为 10000。`ready` 探针仅返回配置的镜像名，Worker 启动时核对该名称和通道可用性。未配置 `DARAOS_HARNESS_SQL_CONTAINER_IMAGE` 的本机运行走子进程路径。

只有控制器挂载 Docker socket。控制器启动时将配置的镜像引用解析为本机镜像 ID，本进程始终按该 ID 创建临时作业。下一次启动时，可变 tag 可能解析到不同的 ID。Worker 的握手保证限于配置名称匹配，发布 digest 由部署方核验。正式部署可将经核验的发布镜像预先拉到该 daemon，以 `仓库@sha256:摘要` 设置 `HARNESS_RUNTIME_IMAGE`，并使用 `--no-build` 启动。

控制器核对请求的 scope、task、当前 attempt 及实时策略。普通解析以该任务登记的 action 和来源记录为依据，Watch 复算以入队冻结的来源、已核验的基线及仍有效的订阅为依据。`HARNESS_PILOT_DATA` 和 `HARNESS_PILOT_STATE/versions` 分别只读挂载至控制器的 `/data` 和 `/state/versions`。控制器从这两处批准的根开始逐级打开规范路径，拒绝符号链接，只复制常规文件。复制时计算 SHA-256，有登记版本或回执等提供预期摘要时再与之比对。登记 DuckDB 文件前先保存已 checkpoint 的快照。

控制器将本次请求核准的文件副本写入独立的 `HARNESS_PILOT_STATE/parse-staging`，映射到临时作业的 `/inputs/...` 并逐文件只读挂载。临时作业以 UID/GID 10000 运行，禁用 Docker 网络，根文件系统只读，禁止新增权限和 capabilities，使用 1 CPU、默认 1792 MiB 内存及等额 memory+swap 上限、最多 64 PID 和 640 MiB 私有 `/tmp`。部署使用 Docker daemon 能直接访问的 Linux 绝对目录，调整路径时须同时维持副本所在的物理目录映射。

转换作业额外获得自己的 `/output` 目录。作业停止后，控制器核对输出文件类型、大小和 SHA-256，再通过 API 与控制器共用的私有 Unix socket 分块传输 Parquet。API 校验控制器的 UID 和本次 attempt/action，写入待发布版本并在任务提交事务中发布血缘。API 是版本卷唯一 writer。Worker 和临时作业通过各自的挂载读取数据，Nginx 仍只转发现有 API 路由。

每个部署使用自己的 staging 目录和 socket。启动时执行器先独占锁定 staging，再核对有所有权标记的目录、Docker 作业及实际挂载。已确认无作业使用的副本在监听前清理。仍使用副本的本部署旧作业最多有 120 秒完成，期满后执行器重新核对容器身份、所有权和挂载，再终止该作业并回收副本。新解析请求等候启动回收。运行中的回收故障只保留对应槽，归属不明的目录由运维在维护窗口核对。

`HARNESS_PARSER_MAX_CONCURRENT` 控制总槽数，默认 1。总槽数为 1 时，后台也能使用该槽。启用多槽时，控制器从 PG 读取当前任务的 `run_lane`，后台使用 `HARNESS_PARSER_MAX_BACKGROUND` 限制占用，给前台留至少一个槽。控制器在出队和复制输入后复核租约、取消、期限与授权。`HARNESS_PARSER_JOB_MEMORY_MIB` 调整临时作业内存。`HARNESS_PARSER_MEMORY`、`HARNESS_PARSER_PIDS` 和 `HARNESS_WORKER_MEMORY` 调整常驻容器限额。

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

## W7 冻结负载复测

在独占的 4 vCPU / 8 GiB Linux 客体内，使用五个 scope、每个 scope 两个 Watch、每份初始 CSV 50,000 行。每隔 60 秒上传一轮，12 分钟内共 60 次上传，随后最多等待 180 秒排空。每档的分母为 65 个前台任务与 120 个后台检查。准入缺口计入未达标，排队 P95 用已准入且有可核验运行时间的任务计算。记录完整的入队、领取、完成时间及 Worker 内解析等待。

| 对照 | 前台／后台 Worker | 解析总槽／后台上限 |
| --- | ---: | ---: |
| A | 1／1 | 1／1 |
| B | 3／2 | 1／1 |
| C | 3／2 | 3／2 |

三档各用独立的 Compose 项目、测试库和状态目录。固定 Worker 288 MiB、控制器 512 MiB 和 128 PID、单作业 896 MiB 和 1 CPU、每进程 PG 池 2+1、控制器 PG 池 2+0、全局模型并发调用数 2。验收门槛为前后台 P95 ≤ 5／30 秒、整机可用内存 ≥ 20%、普通 PG 连接余量 ≥ 20% 且至少 10 个、0 OOM、0 准入缺口及所有已准入任务成功。

### 三档实测结果

**4 vCPU / 8 GiB 的三档均未通过五人灰度门槛。** 实测 SHA 为 `6ead145ed975da3a64faa28b3c5790f1672ff62f`。每档都完成 12 分钟的冻结合成负载和 60 次上传。模型请求由本地压测桩响应，仍经过 Harness 的模型并发准入。

| 对照 | 前台成功 / 65 | 后台成功 / 120 | 前台／后台队列 P95（秒） | 队列加解析等待 P95（秒） | 最低可用内存 | 最少 PG 普通连接余量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 65 | 88 | 42.28／90.38 | 47.40／93.24 | 79.56% | 90（92.78%） |
| B | 65 | 92 | 18.26／83.09 | 30.56／98.29 | 74.21% | 83（85.57%） |
| C | 62 | 120 | 10.75／32.95 | 13.65／32.96 | 71.38% | 85（87.63%） |

A、B 已准入任务分别为 153/153、157/157 全部成功。后台缺口分别为 32、28，均由 `source_revision_superseded` 跳过。C 全部准入，185 个任务返回终态，182 个成功，3 个前台任务因 `global_model_concurrency` 达到并发上限 2 而失败。三档的未完成任务、swap 和 OOM 均为 0。

A 到 B 增加 Worker 后，后台领取更快，计入解析等待的 P95 却从 93.24 秒升到 98.29 秒。C 启用多槽后实测总槽峰值 3、后台 2，消除了后台准入缺口。整机 CPU P95 从 B 的 51.05% 升到 C 的 90.66%，C 的 CPU 峰值为 96.63%。A、B、C 的整机采样分别为 460、456、349 轮，PG 连接峰值分别为 7、14、12，应用连接理论上限分别为 14、23、23。C 的单作业峰值为 133.11 MiB。

后续建议以 C 为对照，优先在 8 vCPU / 8 GiB 客体按同一负载测 CPU 扩容效果，再单独验证提高全局模型并发上限的效果。8 vCPU 规格与调整后的并发额度均待实测。五人灰度继续按原门槛判定。

### 复现命令

用同一代码 SHA 构建 `runtime`、`parser-control`、`ingress` 三个正式目标。以下命令用于专属测试项目，先为当前档设置 `trial_root`、`project`、三个镜像名、对应副本数和槽位数。

```sh
python scripts/harness/w6_capacity.py prepare "$trial_root" \
  --runtime-image "$runtime_image" --parser-image "$parser_image"
cat >> "$trial_root/compose.env" <<EOF
HARNESS_INGRESS_IMAGE=$ingress_image
HARNESS_WORKER_MEMORY=288m
HARNESS_PARSER_MEMORY=512m
HARNESS_PARSER_PIDS=128
HARNESS_PARSER_JOB_MEMORY_MIB=896
HARNESS_PARSER_MAX_CONCURRENT=$slots
HARNESS_PARSER_MAX_BACKGROUND=$background_slots
HARNESS_DB_POOL_SIZE=2
HARNESS_DB_MAX_OVERFLOW=1
HARNESS_MODEL_MAX_CONCURRENT_CALLS=2
EOF
docker compose -p "$project" --env-file "$trial_root/compose.env" \
  -f docker-compose.harness.yml -f "$trial_root/compose.json" \
  up -d --no-build --wait --scale "foreground=$foreground" --scale "background=$background"
python scripts/harness/w6_capacity.py run "$trial_root" --project "$project" \
  --revision "$sha" --expect-replicas "$foreground" "$background" --output "$trial_root/report.json"
python scripts/harness/w7_capacity_recompute.py "$trial_root/report.json"
```

保留 JSON 报告、逐任务时间、准入记录、逐副本和整机资源采样。即使测量未达标，也使用原始记录复算缺口、排队分位数、OOM 和资源余量。

### Dara 提醒与飞书收件人

通过 Compose 的部署环境或受限权限的环境文件向 Scheduler 提供 `DARAOS_HARNESS_FEISHU_APP_ID` 和 `DARAOS_HARNESS_FEISHU_APP_SECRET`。在同一份配置中设置 `DARAOS_HARNESS_FEISHU_AUTO_DISPATCH=1` 以及 `DARAOS_HARNESS_FEISHU_ALLOWED_RECIPIENTS`。沿用已有的飞书应用机器人单聊配置。开启自动派发后，Scheduler 将符合投递策略的 Watch 提醒交给飞书应用机器人。Dara 时间线与飞书投递记录共享 Inbox 条目 ID。网页通过 `GET /conversations/dara` 和 `GET /conversations/{id}/messages` 拉取提醒，并按消息 ID 与版本更新状态。已有投递事件时，提醒的 `notice.delivery` 提供渠道、状态和可选原因；`succeeded` 表示飞书返回了消息回执。普通聊天回复、静默检查、轮询和刷新页面均不会发起飞书投递。浏览时间线和追问保留飞书派发资格；用户若先打开提醒详情并推进已读状态，或先处理、忽略该条，沿用跨渠道去重，飞书不会为这次已确认的提醒再补发。若发送请求已经发出，系统保留实际回执；上次回执未知且用户已确认时，恢复流程停止重发并保留待核实状态。

同一 scope 有多个使用者时，在部署权限文件的各自 token 条目中配置 `feishu_recipient: "open_id:<该使用者已核实的飞书 ID>"`。同一身份的多个有效令牌共享同一绑定。绑定同时受该 scope 的 proactive 收件人权限和部署级出站收件人清单约束。缺少个人绑定的用户仍能在 Dara 查看自己的提醒；若 scope 有可用收件人但无法确定本人，时间线显示 `not_sent`。已有单用户 scope 的唯一单聊收件人配置可继续使用。个人提醒只发给本人。群聊仅接受经授权并获审批的独立发消息任务。更换部署配置后按现有流程重启应用和调度服务。共享 scope 的上线核验应使用两个不同身份，分别核对各自的时间线和飞书收件人。
