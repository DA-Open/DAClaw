# DaraOS MERGE-GATE 主线签收

验收日期 2026-12-08。目标分支为 `DaraOS`。本地签收分支为 `integ/daraos-merge-gate`。待复核的 PR 只有签收文档与脱敏证据，归入 `DaraOS`。

## 冻结代码与双端 CI

| 证据 | 提交 | 内存 | PostgreSQL 16 |
| --- | --- | ---: | ---: |
| 合入后的冻结主线 | `2915601062fae05d88180c3c8f3eef915418f785` | 1,266 | 592 |
| #58 最终候选 | `a9601578dac035b833721c566f4144abe54804fb` | 1,266 | 592 |

两次运行均为 0 失败、0 错误、0 跳过。最终候选另外通过 Docker 构建、Ubuntu/macOS Nix 和供应链检查。两个提交的 Git tree 都是 `b8454bd1dacaa0b4575df49c01a08959d09e03e5`，运行时、前端和回归工作流的文件相同。以下本地实机从冻结主线源码构建。

[主线双端 CI](https://github.com/DA-Open/DAClaw/actions/runs/48074227857) · [最终候选双端 CI](https://github.com/DA-Open/DAClaw/actions/runs/48069845780) · [#58](https://github.com/DA-Open/DAClaw/pull/58)

## 旧入口及本轮保留范围

在独立资料目录启动旧工作台，Chromium 打开 `/data-agent`。使用旧版运行留存的 DAComp #007 SQLite 样本及其原 HTML 报告。`/api/da/connect` 和 `/api/da/tables` 读回 1,480 行、38 列，`/api/da/query` 的三组汇总逐格匹配独立 SQLite 查询，`/api/da/visualize` 返回正常图表。报告预览、下载与原文件的字节一致。Chromium 实际呈现报告正文及 23 个标题。报告与数据的副本、内容及浏览器截图留在本地。

| 能力 | 本轮范围 |
| --- | --- |
| 旧产品入口 | 原入口保留到切流。本轮已抽验样本连接、SQL、图表和旧报告预览与下载。 |
| 新 Harness | 分析、离线图表、HTML 简报、DE 转换、Watch 和 Inbox 纳入本轮签收范围。图表和简报采用冻结源码的双端 CI 验证，并在公网通知实测中从正式 HTTP 取回并渲染。 |
| 概览看板、PDF/DOCX、旧 workflow/story/knowledge | 各自迁移任务后置。旧入口的抽验结论限于本表第一行。 |
| W5 遗留 | 正文“元/万元”结构化单位核验、私有 ECharts helper 耦合保留为原有待办。 |

实际访问共享 Nginx 入口的 `/api/da`、`/api/da/tables`、旧报告预览与下载均返回预期的 404，确认以旧单用户接口为边界的隔离。Harness 入口在同一部署正常服务。

## 正式 Compose 与授权

使用 WSL Linux Docker 上的独立项目、独立目录和 PostgreSQL 16.16。由正式 API、独立前后台 Worker、Parser 和 Scheduler 执行。下表的模型接口使用固定测试应答，测试输入是合成阅览室数据。

| 步骤 | 观察 |
| --- | --- |
| 授权及入口 | 正常令牌获取运行状态，错误令牌得 401，第二身份上传原身份的源路径得 403。 |
| DE 及基线 | 上传 V1，完成 `data_transform@1` 后得到 C1。`data_analysis@5` 写入版本化基线并通过分析时间、报告数值和图表来源验收规则。独立计算核对基线 150,000。 |
| Watch | 注册转换和 Watch 后只上传 V2，自动产生 C2，再触发 `analysis_watch@1`。两轮沿用同一转换，C1/C2 血缘分别指向 V1/V2。复算值 200,000，自动转换复跑模型调用为 0。 |
| Inbox 与重开网页 | Inbox 增量出现唯一 `notify` 项。关闭页面后重新登录，打开同一条目，两次 ID 和正文一致。第二身份无法取得条目、任务或分析产物，浏览器切换身份后列表为空。 |
| 撤权 | 撤销订阅后，详情 404，快照为空，基于撤权前游标的增量包含该条目的 `remove`。 |

冻结源码的回归场景另覆盖 DE 转换失败后停止用上一版结果复算、同内容修复后的恢复，以及两类级联失败时序。这两项证据来自上表的同 tree 候选及主线 CI。本轮飞书实机采用 V1→V2 成功用例。[失败与恢复场景](../../tests/harness_runtime/scenarios/test_w7_transform_watch.py) · [级联场景](../../tests/harness_runtime/scenarios/test_w7_cascading_transform.py)

## PostgreSQL 双验

| 独立数据库 | 起点 | 当前结果 |
| --- | --- | --- |
| 正式 Compose 的全新卷 | 无库表 | 正式 `migrate upgrade` 建库到唯一 head `0006`，随后用于上述全链路。 |
| W6 历史库的只读源卷副本 | 实际 `0006` | 执行冻结版本的 `upgrade` 后仍是 `0006`，逐表比较历史内容摘要相同。 |
| 上述历史库导出后的第二个副本 | 在测试副本上构造的 `0005` | 从 `0005` 执行正式 `upgrade` 到 `0006`，逐表比较 13 个共有业务表的行数和内容摘要，全部相同。 |

含历史的测试副本保留 12 个任务、25 个动作、173 条事件、231 个产物记录、10 条记忆、3 个订阅和 5 个 Inbox 条目。用于构造 `0005` 的源库此前已处于 `0006`，其 `suggestions` 表为空。旧默认分支 `b6fce43d16e5c88ad46c166ca397c02bce5f87e8` 的源码树没有 Harness 迁移目录。

## 公网飞书与同一提醒

### 真模型与正式后台

在新的独立 Compose 项目中，从正式 HTTP 上传合成 V1，生成 DE 衍生表和 `data_analysis@5` 基线，注册转换及 Watch，再上传 V2。独立计算与已核验基线、复算一致，2030-04 开放阅览室座位从 875 增至 1,843。C1/C2 版本号分别为 19/60，源 V1/V2 分别为 1/52。确定性转换的 V2 重跑消耗 0 次模型调用。`gpt-6.2-sol` 共 14 次请求，44,804 输入 token、2,250 输出 token。浏览器在阻断外部资源的条件下，经正式 API 实际渲染 1 份 HTML 简报及 2 份 ECharts 图表。第二身份访问三份产物均得 404。

本机测试驱动提交 HTTP 请求、记录模型输入并比对独立计算。它通过已有授权的模型中转传输真实请求。正式 Worker 负责工具调用、基线和 Watch 判定，独立评分值没有写进输入。逐条核查 14 次请求的系统提示、工具定义、任务输入和错误反馈。两项数值出现在查询结果及 Watch 的正式复算证据中。订阅按用户要求给出合成测试标记和阈值。

### 单条通知与网页重开

应用的历史授权记录、在线本人身份和收件白名单相互匹配。测试驱动先通过正式 API 读取待发内容并核对合成标记，然后在仅一条待发记录的隔离部署中启用 `DARAOS_HARNESS_FEISHU_AUTO_DISPATCH`。正式 Scheduler 自行扫描、检查授权、写入派发记录并调用飞书连接器。北京时间 22:34:31 收到成功回执，随后关闭开关。公网飞书返回 `code=0` 和消息回执，随后用只读接口查询同一消息，返回一致的标题和正文。后台记录恰好一次发送尝试和一次成功结果，收件类型为 `open_id`。

发送后重新打开 Chromium 工作台、重新登录并查看提醒。两次打开同一条目。浏览器详情显示的草稿正文单独计算为 `body_sha256`，以 `c72b7ddca0eb2708` 开头。将草稿标题、一个 LF 和草稿正文拼接后计算 `full_draft_sha256`，以 `1c5d98a26208940d` 开头，与后台派发的完整文本及飞书线上读回内容匹配。脱敏证据包含条目 ID 和线上回执的摘要，供本机复核对应关系。

本人收件已确认。用户在协调聊天提供了飞书客户端截图。经目视核对，截图中的「DaraOS MERGE-GATE 合成验收」、期间 2030-04、座位数 875 → 1,843、增加 968 和 15% 通知阈值均与本次实机提醒一致。飞书已读查询此前返回 HTTP 200 和 `code=0`，当时未返回本人的已读记录。截图留在原聊天。

较早一轮先在网页打开详情，工作台写入已读记录，跨渠道去重抑制飞书派发，后台记录零发送尝试。正式通知轮改为先查 HTTP 草稿、由后台发送、再开网页。在更早的配置诊断中，输出模型名重复包含 `derived_` 前缀，造成派生逻辑名超出本次授权。这两处均在本地驱动修正顺序或参数，沿用冻结源码。

## 本地复核记录

本地原始记录在 WSL Ubuntu 的 `~/daraos-merge-gate-evidence/`。旧版 `legacy-summary.json`，正式 Compose 脱敏数据结果 `fixture2/summary.json`，真模型与公网通知记录 `real4/summary.json`、`real4/model-audit-summary.json`、`real4/public-summary.json`、`real4/browser-after-send.json` 和 `real4/browser-analysis-artifacts.json`。迁移见 `upgrade.log`、`historical-0006-current.log` 及各阶段逐表校验清单。Docker 镜像构建记录见 `build.log`。原始数据库导出、配置、凭据、身份信息和含旧样本的截图仅供本机授权复核。

[结构化脱敏证据](2026-12-08-daraos-merge-gate-evidence.json)
