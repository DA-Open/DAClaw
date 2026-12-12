# Dara Harness B1c 读取授权与恢复

2026-12-10。基线为已签收的 B1a `cbab23a0c47b5a1a55c2fc39b7e251a83e08b3e6`。本卡修复普通读取成功后撤权，缓存回执或 checkpoint 仍可能恢复旧正文的问题。

## 行为

| 入口 | 当前授权 | 失败行为 |
| --- | --- | --- |
| `files.read`、`data.connect`、`data.profile` | 核对真实任务的角色、工具策略、解析后的路径、适用的订阅和版本 | 工具或路径策略拒绝保持 FORBIDDEN。连接器成功后才撤权时，丢弃返回内容并在现有 step 5 记录 FAILED 与结算。 |
| `data.query` | 从持久成功的 `data.connect` 核对来源及注册版本。旧查询以持久 TOOL_ACTION 顺序识别先前来源。实际执行时同时核对正在使用的连接目录。 | 来源撤权为 FAILED/FORBIDDEN，缺失权威连接记录为 FAILED/TOOL_ERROR。没连接的普通新查询继续用原 connector 错误。 |
| `artifacts.read` | 复用 Dialogue 归属与 DeliveryService 规则。普通同 scope 共享仍成立。订阅来源用现有 owner/pause 判定。读取和恢复路径要求普通来源 producer 的参数记录完整。 | 私有/订阅隔离保持 DENIED/FORBIDDEN，来源不可访问保持 FAILED/NOT_FOUND。 |
| cached | 每次读取当前权限，使用已有 Action 和不可变记录。请求冲突仍依据原始 ToolCall 的 request_hash。 | 拒绝时保留旧成功 Action、引用和账目，也不会调用 connector。 |
| checkpoint | 生产 builder 调用 Gateway 的相同授权规则。校验完成、待执行或保存后成功的读 Action 和引用。对旧工具消息以结构化调用和请求哈希核对覆盖。 | 权限或必需记录缺失时，通过 `CheckpointUnreadable` 在模型和工具前整体阻断。保留现有 Memory、Watch 检查和已执行副作用记录。 |

普通文件修改或删除后，合法历史快照依旧可读。现有产物存储按自身哈希读取。版本化来源沿用 `DatasetVersions.resolve_read` 与适用的 Dialogue、表预览、数据卡、Transform/Watch 约束。无持久 schema 或 API 路由改动。外部响应、权限配置格式和原 Action 写入顺序沿用现有实现。

旧 checkpoint 的消息没有逐回执 Action ID。结构完整且请求相同的合法 cached/replay 历史可恢复。出现显式缺失的 Action ID 或未经匹配的成功读取回执时，拒绝恢复。若中断发生在成功 Action 落盘与查询事件写入之间，缺少必要事件的旧查询无法可靠证明来源顺序，按缺少来源证明处理。

## 产物授权复核

共享的 `DeliveryService.artifact_permitted` 按来源任务角色复核普通 `file:` 引用，并沿既有 query JSON→CSV 关联检查来源。新长文件页面、外置数据统计和查询保留实际来源及生产 Action 引用。共享入口会拒绝明确关联到未成功读取 Action 的产物。历史 profile 仍可用同任务的实际 profile Action 识别，手工产物和复算证据继续沿原来的来源和归属规则处理。

合成用例经真实 Gateway、恢复授权和 HTTP 路由检查合法交付。产物落盘与读取 Action 成功之间，底层内容可用于既有内部处理，共享读取不可用。执行途中撤权时只结算一次，失败回执没有正文或引用，产物证据保留。重新授予路径权限时，未成功生成的产物也不会成为可交付结果。

## 订阅恢复兼容

重启后的新 attempt 先以原任务输入快照和现行订阅资源的交集选择连接，再核验并恢复。新查询以实际挂载的连接为准，已撤权但仍挂载的源会阻断执行。查询写出的旧结果继续按当时的授权来源复核。具有完整查询产物来源记录时使用该记录，没有完整来源的历史保存按可证明的旧连接保守核对。查询缓存、checkpoint 和共享 JSON/CSV 读取均经过各自的当前授权，SQL 不用于推测来源。

## 验证与回退

- 三份 B1c 定向场景验证真实 Gateway、DataConnector、DeliveryService 和 Worker。首轮 Windows 安装环境 34 项通过，独立 PostgreSQL 16 用 `-n0` 验证 32 项通过。既有相关回归为 108 内存通过、1 个 Windows 跳过、32 PG16 通过。
- 已覆盖撤路径/撤工具、缺源记录、持久 Action 事件先后、旧 checkpoint、合法重复与崩溃窗口、缺可选表映射的旧连接记录、相同 scope 共享、私有与订阅隔离、实际只读执行后结算。
- 数据卡和项目概览相关兼容用例 14 项通过。
- 仓库与 Harness 不变量 44 项通过，`scripts/lint_repo_invariants.py --scope all` 通过。阶段全量验证按施工顺序在末卡同一提交执行。
- 可整体回退本卡代码，无迁移。回退也会重新暴露此卡关闭的缓存与恢复撤权问题，应同时冻结依赖本卡的 B1b。
