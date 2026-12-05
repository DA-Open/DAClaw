# W4 OPS-HARDEN 验收报告

冻结基线为 `88949311eafd5c1c0cf36e12e1e876794e49cfaa`。两笔本地提交按最新版任务卡拆分。第一笔 `5328ec5157b4f4415ce9566f51c8f2c846b0b532` 接通正式 HTTP 自驱主链路。第二笔原交付提交为 `ac1ebbca948cfe15f89e22fb9df44819184e3731`，包含故障加固、备份演练、清单及本报告。完整 SHA 由交付证据中的 `commit-shas.txt` 记录。

## HTTP 自驱主链路

- 内存和 Docker PG16 都从正常 API 进入。Main 的 V1 基线可以经 `GET /memories` 和 Artifact 读回，包含原始查询与复算证据。选定指标并创建订阅后，大变化由 Scheduler、Worker 自动推进，受控 HTTP 接收端收到一条。小变化的文件确实更新，Watch 复算完成且核验通过，正式决策为 `silent`，接收端收到零条。
- 重复上传和重复事件没有新任务或重发。销毁服务实例与 PG 连接池再启动后，V1 基线与待看结果仍可读，原通知零重发。缺列出现在复算结果及免打扰摘要中。验证、预算失败可经任务接口与轨迹查询，后续正常任务继续成功。
- 双端红测记录了正式 Scheduler 缺少自动派发。第一笔在修复后通过四个 HTTP 用例。默认关闭自动派发，开启时只自动路由到部署白名单与 scope 授权交集内的唯一收件目标。

## 冻结候选真模型实弹

在第一笔的完整 SHA 上，用独立 PG16 和 `gpt-6.2-sol` 跑一轮。正常 HTTP API、Scheduler、Worker 与本地受控接收端完整参与。评分参考值由验收端持有。开跑前审读 Main 和 Watch 的模型可见提示及工具输入，运行时也核对指令未带评分值。SQL 查询返回和 Watch 复算返回保留其正常证据角色。

| 阶段 | 实际金额 | 核验结果 | 本地 HTTP 通知 |
| --- | ---: | --- | ---: |
| Main V1 | 1384.81 | 成功，分析基线包含可复算证据 | 0 |
| V2-A 明显变化 | 1691.04 | 从 V1 的 1384.81 复算，核验通过，`propose_notify` | 1 |
| V2-B 小变化 | 1386.39 | 文件哈希更新，从同一 V1 基线复算，核验通过，`silent` | 0 |

实际 8 次请求，20,079 输入 token、1,296 输出 token，共 21,375。PG 和 ArtifactStore 导出的脱敏轨迹解析 41 项，`missing=0`、`corrupt=0`，脱敏 104 处，密钥、实际中转地址及本机路径扫描 0 命中。证据为 `model/summary.json` 和同目录的脱敏轨迹。

## 故障反例与运行边界

| 验收项 | 结果 |
| --- | --- |
| PG16 的 V3 先登记 | 在真实 V2 事务提交前暂停，V3 先登记后再放行。V2 的 Inbox 原子写为 `silent/superseded`，未占位、未外发，V3 复算到 171 后交付一次。 |
| PG16 的 V2 先提交 | V2 合法发布为 `notify`，在派发前暂停并登记 V3。冷启动后解除暂停，调度器拦下过时 V2，V3 复算并交付一次。 |
| Main 已提交、基线未写 | 中断后冷启动，恢复器从成功任务和原核验记录补写基线，查询和金额可读。再次启动仍只有一份基线，模型调用数不增。 |
| 飞书 HTTP 已发、结果事件未写 | 双端均从发送前保存的 `pending` 恢复。55 分钟内使用同一 UUID，接收端只投递一次，本地使用独立事件键保存成功回执。再次冷启动零重发。超过窗口进入 `manual_confirmation_required`。 |
| 通知撤权 | 待对账通知撤权后零重发。占位后分别撤销部署或 scope 收件人授权，两个反例均零 HTTP。先拿到鉴权响应再撤权的反例，消息 POST 也被拦截。 |
| 全读路径撤权 | 双端对 Artifact 普通、Range 和模型输入产物，任务 Trace、已打开 SSE、Inbox、背景结果工具、记忆 HTTP/工具与轨迹导出均重新核对权限。已打开的流在撤权后关闭，文件内容和新产物引用没有继续输出。准入审计保留已有反馈，隐藏被撤权的输入快照和历史评估。 |
| 执行隔离 | Linux SQL 子进程用 `RLIMIT_AS` 限至 1536 MiB，保留超时强杀、父进程退出后的清理及部署启用时的 `libseccomp2` 禁网。双端分别验证引擎 OOM、进程信号、超时的结构化错误，Worker 继续处理下一条正常分析。 |
| 可选受限 Docker | 本地同源镜像实测查询得到 50。强制到达短时限后遗留容器为 0。容器以非 root、只读根、无网络、内存与 PID 限额启动，仅挂载获准数据文件。 |

任务创建和习惯窗口使用业务时间。手工 PilotClock 只快进指定 `scope_id/actor_id` 的任务业务日期和习惯扫描。取消、租约、心跳、恢复和飞书重放窗使用系统时间。任务截止和运行轨迹使用系统时间域的时间戳，任务创建事件、复算事件和核验事件采用同一时间域。通知有效期和安静时段仍按业务规则判断。双端反例把业务时间固定在独立年份，通过正常 HTTP 查询 Main 和 Watch 的轨迹，验证任务业务日期保留且运行耗时无负值或跨年跳变。

飞书 CLI 在占位前检查实发凭据。历史记录若已占位但结果未知，先按持久状态和脱敏回执核对。达到 55 分钟或重试上限的条目保留在待看区供人工核对，自动停发。真实灰度前仍需用指定测试收件人实测关掉网页后收到一条 Watch 通知，并验证重启不重发。公网飞书验收留待授权的真实灰度。

普通 `GET /inbox` 只显示当前有效的提醒。条目的 `status` 继续记录待看或已读状态，可选的 `delivery` 单独记录飞书投递状态和原因。用当前 scope 的凭据显式查询 `GET /inbox?delivery_history=true`，可以查看有投递记录的历史条目，包括已过期或被新数据版本替代的提醒。查询仍需订阅及冻结来源的读权限。

```bash
curl -fsS -H "Authorization: Bearer $HARNESS_TOKEN" "$HARNESS_API/inbox?delivery_history=true" \
  | jq '.[] | select(.delivery != null) | {id, status, delivery}'
```

- `not_sent` / `recipient_not_unique` 表示收件人不唯一，尚未发送。同一条提醒只登记一次。配置恢复唯一后，自动投递会重新核验授权、有效期和数据版本。
- `unknown` / `receipt_unconfirmed` 表示发送结果未获确认。`manual_confirmation_required` 表示自动重放已停止，`replay_window_expired` 和 `attempt_limit_reached` 分别表示超过窗口和达到重试上限。数据更新后，旧提醒停止自动重放。历史查询在窗口内保留未知结果，超窗后显示需人工确认。先核对接收端与脱敏回执，再决定是否处理。
- 整个 scope 撤权时，恢复器对未结记录追加一次 `denied` / `scope_revoked`，禁止后续重放。运维通过持久投递日志核对 `previous_status`。历史 `unknown` 继续表示送达未知，迟到的未知结果也不会恢复自动发送。

## 连接池和恢复

按每进程 `pool_size=2`、`max_overflow=1`，API、Scheduler、前台 Worker 和后台 Worker 各一进程，连接预算为 `(2+1)×4=12`。Docker PG16.16 实测扣除保留位后可用 97，并验证可用位缩至 11 时预算不满足。不同副本数可用 `scripts/harness/w4_pg_ops.py pool --processes API SCHEDULER FG BG` 复核，其中四个实参均为整数。

演练先让原服务停止写入，再执行 `pg_dump`，连同 ArtifactStore 与冻结版本目录形成含 28 项 SHA-256 校验的备份。实体移走两个原目录后，经 `pg_restore` 恢复到独立空 PG16 数据库和新目录。恢复过程校验旧 URI、版本物理路径的迁移，实际迁移 26 个 Artifact 引用及 1 个冻结版本路径。恢复系统通过 HTTP 读回旧基线 50，上传 V2 真实复算到 69，HTTP 外发 0。数据源的逻辑名称保留以维持订阅匹配。备份与恢复命令由同一脚本提供，凭据从 `DARAOS_HARNESS_DATABASE_DSN` 读取。恢复验收见 `backup/focused.log`。

## 双端全量和静态核对

使用各自隔离的数据库环境原样执行 `.github/workflows/harness-tests.yml` 的两个 `pytest` 命令。基线和候选按 JUnit 的类名、用例 ID 逐项对照。两组唯一迁移 head 为 `0006`，静态防御性写法扫描命中 0，受保护路径改动 0。清单为 **14 active / 1 pending**，唯一 pending 项为 S4b。

| Job | 基线通过 | 执行 | 通过 | 失败 | 错误 | 跳过 | pytest_rc | 新增 | 旧用例删减 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| harness-memory | 1038 | 1054 | 1054 | 0 | 0 | 0 | 0 | 16 | 0 |
| harness-pg16 | 415 | 433 | 433 | 0 | 0 | 0 | 0 | 18 | 0 |

日志和 JUnit 位于交付证据的 `baseline/`、`candidate/`、`red/`。首轮全量发现了无名称 Artifact 和已有反馈审计兼容性问题，分别复核了原范围请求与撤权后的反馈记录。双端本地环境使用 Python 3.11 和 `openai==2.54.0`。本轮验收在本地执行。白名单外按确认只补了 HTTP/工具记忆、PG 轨迹导出、鉴权后发送门和复算时间戳的必要接线。PG 导出 CLI 以当前策略文件复核权限，实测解析 52 项，缺失和损坏为 0，见 `candidate/pg-export-cli.log`。

## W4 补修验收

本补修追加在原两笔提交之后。候选偏好按其父 Watch 任务复核权限，保留每条提案独立的来源标识。Feishu 首次尝试记录和占位同时落盘，提交后、发出 HTTP 前中断可在窗口内恢复。已有占位但缺少尝试和回执记录的历史项仍按运行手册人工核对。SIM-1 与正式 PG 导出共用权限检查。

内存与 Docker PG16 的 8 个反例在补修前全部重现，补修后全部通过。正式 PG CLI 与 SIM-1 实跑在授权和撤权两种状态下的任务和产物 ID 集合一致，撤权后均隐藏 Watch 结果。最终本地 CI 内存 1,058 项、PG16 437 项，共新增 8 项。两组均为零失败、零错误、零跳过，原 W4 的 1,487 个用例全部保留。

## 单人真模型 Web 自用快进指引

1. 用独立测试账号和测试 PG16。策略的 `tokens` 记录该账号的 token SHA-256、scope、actor，并授予 Main 和 Proactive 同一测试台账与冻结目录。让 API、Scheduler、前台与后台 Worker 从同一 shell 配置读取 DSN、策略、ArtifactStore、版本根和以下 PilotClock 环境。将 `MODEL_CONFIG_FILE` 指向本机私有的模型 YAML，模型为 `gpt-6.2-sol`，协议为 `openai_responses`，密钥字段引用 `CODEX_PENGUINE_KEY`，中转配置仅在本机注入。外发保持关闭或只接已配置的 loopback。

   ```bash
   export DARAOS_HARNESS_PILOT_CLOCK_SCOPE_ID=w4-web-solo
   export DARAOS_HARNESS_PILOT_CLOCK_ACTOR_ID=w4-web-owner
   export DARAOS_HARNESS_PILOT_CLOCK_FILE="$PWD/.pilot-clock"
   pilot_at() {
     printf '%s\n' "$1" > "$DARAOS_HARNESS_PILOT_CLOCK_FILE.next"
     mv "$DARAOS_HARNESS_PILOT_CLOCK_FILE.next" "$DARAOS_HARNESS_PILOT_CLOCK_FILE"
   }
   ```

2. 先调用 `pilot_at` 写入第 1 天带时区的时间，再从同一配置启动 `python -m harness.api`、`python -m harness.scheduler` 和 `python -m harness.worker --lanes foreground background --model-config "$MODEL_CONFIG_FILE"`。用 `npm --prefix web run dev:harness` 打开既有 `/harness.html`，以该账号的 token 登录。第 1 天对一份有明确业务口径的台账提出同一个可复算指标问题，等分析成功后刷新待看区。终端依次写入第 4 天、第 7 天的时间，每次等当前分析与 Scheduler 巡检完成再推进。第 4 天沿用会话，第 7 天点击「新建会话」再问相同指标。逐轮查看结果和订阅建议，避免跳过有效期。
3. 在「订阅与偏好」核对习惯建议的三轮证据，选中目标列与变化阈值并「接受建议」。要验收上传后的自驱 Watch，定时巡检先留空并检查免打扰设置。回「分析任务」填写原订阅数据源，选择新版文件并点「登记并触发检查」。上传后不继续提问，在「待看区」刷新并查看已核验提醒。如果已连本地受控接收端，同时核对收到的一条通知。
4. 在待看区亲自点「无帮助」。再上传一份新版本并查看下一轮实际的 Watch 结果与决策。立即记下接受时间、反馈和待看状态，再推进业务日期。PilotClock 的跳跃本身不会制造后台 Watch 事件，上传的数据版本为这一步提供触发。一次决策的变化只记录为该次验收观察。
