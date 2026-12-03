# DaraOS Harness 试用部署

从仓库根目录使用 `docker-compose.harness.yml`。默认启动一个 PostgreSQL、一个 API、前台和后台 Worker 各一个、一个 Scheduler，以及工作台入口。API 和 PostgreSQL 只在容器网络内可达。宿主机使用 `http://127.0.0.1:8088/harness.html`，入口转发 `/api/harness/*`，其余 API 路径返回 404。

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

- 默认每个运行进程最多 3 个 PG 连接。四个长期 Harness 进程共可占用 12 个连接。通过 `HARNESS_DB_POOL_SIZE` 和 `HARNESS_DB_MAX_OVERFLOW` 调整。
- Worker 各自有 2 GiB cgroup 内存上限及自动重启。试用配置的两个 Worker 最多并行执行两个本地 SQL 子进程。SQL 子进程启用 Linux seccomp 网络限制、DuckDB 512 MB 内存配置和 1 GiB 临时文件上限。数据文件上限为 500 MiB。查询和复算的进程截止时间上限为 120 秒，任务截止时间更短时按任务截止时间结束。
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

```sh
docker compose -p daraos-pilot -f docker-compose.harness.yml stop ingress api foreground background scheduler
docker compose -p daraos-pilot -f docker-compose.harness.yml exec -T postgres pg_dump -U harness -Fc harness > harness.dump
docker compose -p daraos-pilot -f docker-compose.harness.yml run --rm -T --no-deps --entrypoint tar api -C /state -czf - artifacts versions > harness-files.tar.gz
```

在独立的空恢复库和独立状态目录使用 `pg_restore` 与归档，并按上述容器路径挂载。恢复检查至少包括打开一个已完成 Main 产物、读取一条历史订阅结果和复算一次新版文件。检查通过后再恢复试用流量。正常试用期间保留全部已登记版本和可追溯产物。清理孤儿文件前先停写并比对版本事件与产物表中的引用，保留一份已验收的恢复副本。
