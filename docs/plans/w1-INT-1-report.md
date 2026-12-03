# W1 INT-1 收口验收

2026-12-03。原 INT-1 以 `origin/DaraOS@accdc848` 为基线。复审分支 `feat/harness-int1-workbench` 叠在 `feat/harness-int1-backend` 的收口提交上。原工作台验收使用受控脚本模型、真实 Harness API／Worker／Scheduler、DuckDB 和 Docker PostgreSQL 16，入口使用仓库的 Nginx 配置。

## 分轨回归清单

`a83d8502` 登记 15 个灰度验收组。7 个已有验收证据的组进入 `active_now`，8 个 `pending_by_card` 项分别归 `FB-1`、`SIM-1`、`OPS-HARDEN` 和 `S4b`，这些卡项计入通过数的数量为 0。清单及所引用的定向回归合计 74 项通过，生产 Python 改动 0 行。

## 后端断点与反例

`da85db95` 增补的 `/tasks` 回归走真实 HTTP、Worker、SQL、任务持久化和 `BaselineWriter`。任务和 `ANALYSIS` 基线正文都可读到提交时的 `conversation_id`。老基线没有该字段时，习惯检测继续从原任务查会话。

| 验收 | 内存及 PostgreSQL 16 实测 |
| --- | --- |
| 第 1、4、7 天跨会话 | 从空分析基线开始实际执行 3 次，复用第一个会话一次，第 3 次改用新会话。建议包含对应的三条任务和业务时间证据。 |
| 换问法指纹边界 | 三个不同中文问法执行同一组规范化 SQL 时形成一张建议。同样给出净销售额，第三次把 SQL 别名从 `net_revenue` 改为 `total` 时，得到两个指纹，未达到 3 次门槛。既有规则会归一化 SQL 字面量。指纹反映数据源与 SQL 结构，无法判断自然语言或业务口径是否语义相同。 |
| 顺序对调 | 单查询两指标的两种列序、双查询的两种查询顺序全部通过。多候选省略 `watch` 得到 HTTP 400，建议仍待确认。显式选择 `net_revenue` 后，订阅、实际复算和待看正文都对应净销售额，50→69，订单数仍为 2。 |
| 不支持监控 | 多行结果和只有文本的查询显示为不可直接监控。`'007'` 这类数字外观的文本列，手动创建与接受建议均会被拒绝。新查询证据保留实际数值类型，只有 CSV 值的历史基线沿用有限数值识别。 |
| 粒度反例 | 托运保费目标按托运单汇总为 85.84，连接后直接汇总为 124.05，评分拒绝。合法搬运明细合计 80.24，盲目 `DISTINCT` 得到 62.92，评分同样拒绝。四种 SQL 在两端分别执行，评分只读取 Main 已生成的基线和正文。 |
| 双时钟 | 将隔离用户业务时间拨快 7 天，任务与基线按业务时间记账。模型调用事件和任务更新时间仍走系统时间。另一条在途任务保留原 attempt 和 deadline，未被 Scheduler 取回，Worker 心跳按系统时间续租。 |

先红记录见 `int1-backend-red.log` 中的会话与业务时钟断言，以及 `int1-watch-red.log` 中的选列断言。修复后 `int1-backend-focused.log` 为 66 项通过。`src/harness/prompts/data_analysis_v2.md` 于 2026-12-03 加入通用粒度提示，要求核查连接键、业务粒度和连接基数，并保留合法重复。防撞题检查覆盖真实 D2 和两个新夹具的表名、字段名与金额。模型可读取授权数据和普通业务提问，参考金额由运行后的评分端使用。自动化中的 SQL 由脚本指定，因此粒度反例只验证运行链路和评分判据。

隔离业务时钟默认关闭。试用实例可同时设置 `DARAOS_HARNESS_PILOT_CLOCK_SCOPE_ID`、`DARAOS_HARNESS_PILOT_CLOCK_ACTOR_ID`、`DARAOS_HARNESS_PILOT_CLOCK_FILE` 来指定一位测试用户。时钟文件使用绝对路径，内容为一行带时区的 ISO 8601 时间。推进时将同目录的新文件原子替换为该文件，等当前分析落库后再跳到下一天。巡检到期、租约、心跳、超时与计费继续按真实时间运行。

## 真模型 D2 候选闭环 · PENDING_API_QUOTA

真模型口径正确性、预算内完成、基线落库和 Watch 执行仍未验证。此前 DeepSeek 模型列表预检返回 HTTP 401。DashScope 的 `qwen-plus` 列表可读，但首次生成请求返回 HTTP 403 `AllocationQuota.FreeTierOnly`，严格运行退出码为 1，结算模型调用数和 token 均为 0。没有生成分析基线，也没有运行 Watch。本轮按调整口径跳过外部模型调用。

准备可实际调用的 `DARAOS_HARNESS_MODEL_*` 配置和对应凭据后，在仓库根目录运行以下命令。`--strict` 会让已知问题和其他验收失败一样返回非零。

```bash
PYTHONPATH=src:. python -m scripts.harness.p2_demo --case D2 --strict \
  --max-model-calls 20 --max-total-tokens 100000 --out /tmp/int1-d2-real
```

候选通过门槛包括正确的 Main 基线、实际运行且通过校验的 Watch、预算内结束以及一条有效待看。历史 D2 结果参见 [P2 验收记录](p2-acceptance.md)。

## 工作台单人闭环

Chromium 中，用户 A 从空分析基线和空建议列表开始。第 1、4 天续用同一个会话，第 7 天点击「新建会话」。三次从网页提交的分析自然生成一条建议，证据区列出三次提问和各自的 UTC 业务时间。

建议和手动监测初始都保持空选，明确标记不可直接监控的查询。手动监测显式选择第 2 条查询的 `net_revenue`，创建返回 201，随后撤销该演练用监测。再通过建议卡显式选择相同指标，设置 5% 阈值和每分钟 UTC 巡检，勾选「仅本周」后接受，接口返回周日 `23:59:59 UTC` 的到期时间。

关闭所有工作台页面后，通过版本接口上传 V2。登记时入队数为 0，Scheduler 到期后按版本 75 复算。净销售额由 50 变为 69，最终入箱 1 条。重新打开工作台查看正文并点击「有帮助」，请求只带 `{ "label": "useful" }`，决策记录保存 `useful` 和来源 `explicit`。

另用一组退款分析自然生成建议，第 22 天从页面忽略，第 29 天再次经过习惯检测。同指纹证据仍在 14 天窗口内，距忽略已经 7 天，待确认列表为 0。

## 双人隔离与共享入口

切换身份后，浏览器已清理 A 的会话与任务恢复键。用户 B 持合法令牌访问 A 的任务、基线、建议操作、待看详情和产物，五处均返回 404。共享 Nginx 入口对 `GET /api/da/healthz` 与 `POST /api/da/chat` 均返回 404。

验收中结束并重新启动运行 API、Worker 和 Scheduler 的进程，保留 PostgreSQL 及产物目录。新 Scheduler 跨过下一分钟巡检点后，原订阅仍只有一个复算任务、一条原待看，`useful` 评价仍可读取。最终浏览器共发起 98 条请求，旧入口或 9119 请求为 0，无页面脚本错误。

## 复跑与证据

复审使用 `origin/DaraOS` 的 `accdc8487f474d3628e729ccd18c1571ba7d5289` 作为对照基线。#49 在 `da85db9512ecf6ccef7dc9844cab4494e56da9b5` 上追加 `4ee2c59083e594e149c24d259a2d4a12bb2f4011`。#50 以这笔 #49 收口为直接基点，将原 `43338251199a1a47a64daf8aae40722c1d4c80f0` 重放为 `0e1bd56025ed385a1b54b43f2e36fb493e800e85`。

#49 定向回归通过 65 项，其中 C6 在内存和 PostgreSQL 16 各通过 15 项。PilotClock 启用时的启动日志包含 scope 和 actor，关闭时不输出该行。C6 的分析订阅均以单行查询中的净销售额或订单数作为监测值。

复审构建和全量回归使用以该重放提交为基点的 Git 树 `231ea51980fe51c7196c7662ae8cac2f9f63f12a`，其中已包含会话 ID 与 CI 收口。#50 本地收口提交与实测树仅相差本报告的验收记录，可用 `git log -1 --format=%H -- docs/plans/w1-INT-1-report.md` 查看提交 SHA。

双端回归在 WSL Ubuntu 和 Docker PostgreSQL 16.16 中执行。

```bash
python -m pytest tests/harness_runtime -q -n0 -o addopts="" -m "integration or not integration"
```

| 阶段 | 非集成（内存与单测） | PostgreSQL 16 集成 | 通过 | 失败／错误／跳过 |
| --- | ---: | ---: | ---: | ---: |
| `accdc848` 基线 | 982 | 368 | 1,350 | 0／0／0 |
| 第 2 笔后端回归 | 999 | 380 | 1,379 | 0／0／0 |
| 第 3 笔原样复跑 | 999 | 380 | 1,379 | 0／0／0 |
| #49／#50 复审全量回归 | 1,000 | 380 | 1,380 | 0／0／0 |

原 INT-1 的两次回归均保留 `accdc848` 的 1,350 项，新增 29 项。复审 JUnit 逐项对照保留原 INT-1 的 1,379 项，另新增 1 项 PilotClock 启动日志单测。复审全量用时 12 分 24 秒。

- 迁移 `PYTHONPATH=src python -m harness.storage.migrate heads` 返回单一 `0006`。本分支无迁移改动。
- 原 INT-1 的 TypeScript 检查与独立 Vite 构建通过，当时的 HTML、JS 与 CSS 构建产物与浏览器验收所用产物的 SHA-256 一致。
- 复审在 Node `v22.23.5` 上运行 `npm ci` 和 `npm run build:harness`，TypeScript 与 Vite 均通过。安装审计列出锁定依赖中的 25 项告警，其中 1 项为 critical。CI 仅在相关 PR 路径变更时触发，权限为 `contents: read`。
- Node 定向验证覆盖新会话的 `conv_` 前缀、身份间的存储隔离和请求重试键复用。已保存的会话沿用原 ID。
- #49 与 #50 相对 `origin/DaraOS` 的指定 GNU grep 均返回 1，输出 0 命中。复审后的 #50 相对 #49 共 5 个文件，均属工作台前端、构建 CI 与本报告。
- 复审证据包括 `pr49-targeted.log`、`pr50-build.log`、`pr50-full.log` 和对应的测试 JUnit XML。原工作台浏览器验收保留了日志、建议区与待看区截图，以及重跑脚本 `workbench-smoke.py`。
