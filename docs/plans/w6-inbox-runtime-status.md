# Inbox 增量与后台状态接口

## Inbox 首次读取和轮询

- `GET /inbox` 保持原有数组结构，`delivery_history=true` 继续返回旧接口的历史视图。
- `GET /inbox?snapshot=true` 返回 `{items, cursor}`。客户端替换本地列表，并保存该游标。每条快照数据含递增的 `version`。
- `GET /inbox?after=<cursor>&limit=100` 返回 `{changes, cursor, has_more}`。`upsert` 包含 `id`、`type`、`version` 和当前授权下的完整 `item`。`remove` 只包含 `id`、`type`、`version`。客户端按同一条目的版本覆盖或移除，并随页面保存新游标。原请求可重发。
- 当后面仍有事件需要读取时，`has_more` 为真。旧版本正文会被省略，所以 `changes` 为空时也要按 `has_more` 决定是否继续翻页。权限、条目有效期或当前版本变化后，同一游标的重试可能返回新的投影。
- 游标只供当前 scope 使用。切换身份时清掉本地列表并重新读取快照。收到游标错误 400 时重新读取快照，也适用于签名密钥轮换后恢复。

发布和已读与相应变更标记在同一事务落盘。撤销订阅在同一事务取消条目并记下移除来源。已完成任务的取消请求按既有幂等规则保持其终态。读取快照或增量时，服务检查当前订阅、数据版本、角色资源授权和业务时钟，按当前授权生成公开增量。过期或配置撤权仅为曾在该同步视图中出现的条目记录一次移除。从未可见的 `silent` 决策不进入同步视图。公开变更事件只持久化条目 ID、变更类型和版本。

PostgreSQL 写入在申请事件号之前取得 scope 事务锁。读取快照和增量时先取得已有的主动任务 scope 锁，再在同一事务内持有事件锁，形成可见条目和游标的一致边界。游标只推进到已处理的 Inbox 事件。内存实现通过同一存储锁完成相同操作。

签名默认随机生成，存于各实例已共享的持久 `artifact_root/.inbox-cursor-key` 文件。多实例必须使用同一键，可另配置所有 API 实例共享的 `DARAOS_HARNESS_INBOX_CURSOR_SECRET`，用随机生成的至少 32 字节密钥。备份签名文件时按凭据保护。轮换后旧游标失效，按 400 重取快照。

## 后台检查状态

`GET /runtime/status` 中每个订阅含 `next_check_at`、`next_check_reason`、`recent` 和 `checking_task_id`。

- `next_check_at` 按 Scheduler 使用的业务时钟、cron 与 `schedule_effective_at` 计算。暂停、撤权、过期或下次检查晚于有效期时返回 `null` 及相应原因。仅数据更新触发的订阅返回 `null` 和 `waiting_for_data`。
- `recent` 返回最近五个已结束任务，包含 `task_id`、持久化终态、`completed_at` 和可公开的终态原因。仍未结束的检查作为 `checking` 显示，其任务编号记录在 `checking_task_id`。
