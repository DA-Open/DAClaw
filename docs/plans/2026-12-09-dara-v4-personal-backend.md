# Dara v4 会话和个人服务 API

所有路径以 `/api/harness` 为前缀，身份沿用现有 Bearer 令牌。

| 方法与路径 | 客户端契约 |
| --- | --- |
| `PUT /projects/{id}/pin`、`PUT /conversations/{id}/pin` | 传入 `{"pinned": true}` 或 `false`。其他设备重新读取列表即可同步。排序依次为置顶状态、既有活动时间、ID。置顶操作后重新请求首屏，再用新游标翻页。 |
| `DELETE /projects/{id}`、`DELETE /conversations/{id}` | 删除为本人可重放操作。项目级联隐藏会话并撤销项目绑定。已排队的回合取消，已领取的回合进入取消流程。只有授权的本人能重试删除。Dara 保留永久入口，清历史继续使用现有清除接口。 |
| `POST /conversations/{id}/messages/{message_id}/supplement` | 目标是最近一轮的用户消息 ID，请求体为 `{"text": "..."}`，带独立 `Idempotency-Key`。成功沿用原任务和回复槽，返回确认时的时间线版本。已领取、已存在更新回合或会话归档时返回 409。客户端保留草稿，并用普通发送接口排为下一轮。 |
| `GET /conversations/{id}/messages` | 排队中的助手槽带 `queue_position`，从 1 开始，前面的未结束回合计入位置。网络断开后重取时间线可恢复。提交、排序和重试沿用旧契约。 |
| `GET /me`、`PATCH /me` | 昵称字段 `nickname` 可传空字符串清除。 `use_memory` 控制普通及 Dara 文本回合的自动个人偏好。个人主动暂停、scope 暂停和全局暂停状态分别返回。 |
| `GET /me/memory` | 返回 `confirmed` 与 `candidates`。候选列出来源和摘要；查看正文、确认、拒绝或忘记沿用 `/memories/{id}` 的现有接口。客户端分别展示两组。 |
| `PUT /me/proactive-pause` | 传入 `{"paused": true}` 或 `false`。同 scope 的其他 actor 各自控制。已授权的历史提醒仍可读，普通和 Dara 仍可聊天。 |
| `GET /me/watches?metric=...` | 列出本人当前可访问的指标关注，包含项目名、指标、查询序号、目标、版本和暂停状态。按指标列、目标或已登记的 `focus` 名称精确匹配。 |
| `POST /conversations/{id}/actions`、`POST /conversations/{id}/actions/confirm` | 选择具体关注后用 `operation="revoke"` 和 `subscription_id` 生成确认令牌。令牌绑定当前身份、会话和版本。Dara 或项目会话中「不再关注」或「取消关注」返回 `watch_choices`。只有明确指标且唯一匹配时附确认提议，写入须由用户确认。 |
| `GET /conversations/{id}/reminders/{message_id}`、`POST .../feedback` | 详情返回 `feedback`。负反馈支持 `feedback_reason`，保留编辑版本。重开详情读取同一理由，清除后理由和评分一并清空。 |

补充只修改未曾领取的原始回合，保留来源、模式、幂等键、任务 ID 和时间线位置。抢占发生时，PostgreSQL Worker 跳过正在补充的任务行，下次领取读取提交后的目标。重试沿用原回合输入，既有补充收据可重放。删除标记、项目来源解绑、关联回合及预览取消、关联订阅撤销和工作流收口在同一事务提交。并发持锁时会短暂重试，持续冲突返回 409。失败可重送同一个删除请求。Scheduler 会修复旧版遗留的排队任务和未收口工作流。物理数据按已有留存策略管理。

自动记忆最多选 4 条本人当前已确认的个人偏好，每条最多 350 字符，仅进入普通和 Dara 文本回合。候选、来自其他账号的内容、项目或来源绑定的记忆均不进入此路径。确认推断保留正文来源，项目分析和习惯建议的原文不会随确认进入普通对话。被采用的偏好 ID 随回合保存；忘记、修订或过期后对应回答不可再取。所依赖的偏好仍在当前授权集合内时，近期问答可以承接。含个人偏好的回答不会进入滚动摘要。关闭自动使用后，后续回合停止加入偏好，既有记录按其原授权展示。习惯建议在全局、scope 或本人主动服务暂停时隐藏，关联会话删除后也不能通过建议入口恢复订阅。

## 统一迁移的个人服务部分

- `dialogue_projects`、`dialogue_conversations` 各增 `pinned BOOLEAN NOT NULL DEFAULT false` 和可空的 `deleted_at TIMESTAMPTZ`。
- 新表 `dialogue_profiles` 使用 `(scope_id, actor_id)` 复合主键，另有 `nickname VARCHAR NOT NULL`、`use_memory BOOLEAN NOT NULL`。没有个人设置行时，应用默认空昵称和启用自动偏好；创建时由应用填充。无历史回填，也无额外索引。
- 任务补充收据及偏好依赖使用原有 `dialogue_entries.body`，actor 暂停沿用现有运行控制事件。没有额外的表或列。
