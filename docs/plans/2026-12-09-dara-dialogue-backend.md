# Dara 对话后端与前端对接

实现基线 `DaraOS@2915601062fae05d88180c3c8f3eef915418f785`。工作树分支 `feat/dara-conversations`。新接口随 Alembic `0007` 部署，使用现有 Harness Bearer 令牌和 `/api/harness`。Dara 由 `(scope_id, actor_id)` 决定。同 token 在其他设备重新进入会获取同一个 Dara。普通和项目会话均归创建者。共享 Nginx 对新增方法和路径逐项放行，旧 `/api/da/*` 仍由旧产品入口提供。

## 操作和响应

| 方法与路径 | 调用约定 |
| --- | --- |
| `GET /conversations/dara` | 懒创建或返回永久入口、`new_reminders`。浏览位置变化走单独的 `browse`。 |
| `POST /conversations` | 输入 `title` 和可选 `project_id`。空白编辑页可在首次发送时才创建会话。 |
| `GET /conversations` | 分页返回普通和项目会话，可按 `project_id`、`archived` 筛选。`before` 原样传回。活动时间、ID 降序。空会话用创建时间，提交发言或首次落位的主动卡片更新活动时间。读取、反馈及状态刷新不重排。 |
| `GET /conversations/{id}`、`PATCH /conversations/{id}` | 获取会话或设置 `archived`。Dara 不可归档。 |
| `POST /conversations/{id}/clear` | 清除 Dara 可见历史，失效旧游标与旧任务内容。保留独立的长期记忆和订阅生命周期。 |
| `POST /conversations/{id}/messages` | `Idempotency-Key`。输入 `text`、可选 `reply_to`、`mode` 与 `source_ids`。`mode` 选 `text`、`analysis` 或 `transform`，后两者需显式选项目的来源。要求「和上次对比」时先引用项目历史中的具体分析。返回 `message_id`、`reply_id`、`task_id` 和 `events_url`。请求重试可复用同键。同键改正文或输入会得到 409。 |
| `POST /conversations/{id}/messages/{message_id}/retry` | `Idempotency-Key`。仅最后一轮失败或取消后可发起新任务，保留原消息 ID 和回复槽。来源已更新时返回 409，应按现行来源版本重新发送。 |
| `GET /conversations/{id}/messages` | 默认取尾页。`before` 翻旧，`after` 补拉。条目含 `id`、`position`、`version` 和 `kind`。同一轮的用户消息与助手槽成对返回，从用户消息开始排列。`limit` 按轮次或卡片计，`after` 按变更版本返回。缺权限的提醒或派生回复只返回失效标记。清除后旧游标返回 `reset: true` 和 `after: null`。客户端应丢弃该会话缓存并重取尾页。 |
| `GET /conversations/{id}/search` | `q` 按字面检索本人会话里的用户文本，支持 `before`。同一结果关联其当前可读回复。可将任何仍可见的旧条目作为 `reply_to`，无需翻到最近上下文内。 |
| `GET /conversations/{id}/messages/{message_id}/artifacts` | 返回通过核验且当前可读的正文、图表和 HTML 简报入口。 |
| `PUT /conversations/{id}/browse` | 提交消息接口返回的 `after` 游标推进浏览位置。不会写入 Inbox 已读。 |
| `GET /conversations/{id}/reminders/{message_id}` | 显式打开详情，返回证据。待处理条目转为已读。追问单独读取证据，保留当前已读状态。 |
| `POST /conversations/{id}/reminders/{message_id}/feedback` | 沿用 Inbox 反馈契约，支持处理、忽略、评价原因、版本冲突及清除。 |
| `POST /conversations/{id}/actions` | 指定 `subscription_id` 和 `operation`，可提出 `pause`、`resume` 或 `preferences`。针对提醒发送「别推了」或「暂停提醒」也会随发送响应附上确认提议。 |
| `POST /conversations/{id}/actions/confirm` | 提交 `token`。确认校验会话归属、订阅权限、有效期与版本。暂停重试使用同一事件键，偏好确认沿用原有校验，同一确认重放返回已保存的结果，不同提议仍参与版本冲突。 |
| `POST /projects`、`GET /projects`、`GET /projects/{id}` | 新建、分页列出或打开个人项目。 |
| `GET /projects/{id}/available-sources` | 查询当前 Main 和 Proactive 均获准的可绑定表，支持 `q` 与 `limit`。部署者预配的源文件可显示为待导入，已登记的原表与 DE 发布表带版本。 |
| `POST /projects/{id}/sources`、`GET /projects/{id}/sources` | 用来源目录返回的 `path` 绑定，再获得后续选择的 source ID。未登记的预配置原表返回 `awaiting_upload`。已绑定路径仍使用运行时权限。 |
| `PUT /projects/{id}/sources/{source_id}/versions` | `Idempotency-Key`，二进制上传。首次导入与后续版本复用数据版本服务。派生表由已登记的 DE 转换发布。 |
| `DELETE /projects/{id}/sources/{source_id}` | 撤销项目绑定，旧受限回复和依赖随之不可读。重新绑定产生新的 source ID。 |

打开普通聊天时 text 模式不读项目表。DA 和 DE 提交会锁定选定的数据版本。发布转换后沿用 `POST /data-transforms/{task_id}/register`，再将目录中的派生表绑定到项目。Watch 继续使用 `/subscriptions/watch-candidates` 和 `POST /subscriptions`。来自项目的提醒带 `project_id` 与 `conversation_id` 供工作台回跳。上传触发复算和主动判断由原 Worker、Scheduler 执行。

消息按 `id` 合并，同一消息保留最高 `version`，按 `position` 展示，同位置先用户消息后助手回复。增量请求在 `has_more` 为真时继续推进 `after`。翻旧页时保留实时补拉游标。任务进度可沿用 SSE，用 Bearer 令牌访问 `events_url`，服务端会话消息仍通过 `after` 同步。`events_url`、`full_text_url` 和产物 `url` 均相对 `/api/harness`。

助手 `text` 可作为预览。`preview_truncated` 表明正文是否截断。`full_text_url` 指向使用相同权限复核的产物接口，支持原样下载和字节 Range。预览会保留合法 UTF-8 边界。旧任务、分析档案和工具产物继续使用各自接口。

## 一致性和范围

用户消息、回复槽和任务同事务落库。Worker 按会话位置接单，其他会话可并行。对话轮次与提醒通过时间线的持久位置、投影版本和 actor 绑定合并。Dara 消息刷新用现有授权 Inbox 视图协调投影，增量分页按持久变更版本返回。页面读取、角标和引用取证都不触发外发。后台暂停后仍可发起前台对话，部署全局停用继续限制 Worker。历史 scope 共用订阅沿用旧 Inbox 的可见范围。项目对话新建的订阅及其产物按 actor 复核，私人 Dara 始终只接收可核验归属本人的提醒。

模型读取至多 8 个近期条目中的合格问答，并附上同一会话更早回合的持久抽取摘要。摘要按完成顺序推进，每次至多检查 64 个旧回合，只摘取成功且无来源依赖的文本回合。它保留最早 3 条摘要和最近 6 条较早摘要，记录覆盖到的时间线位置，送入模型的摘要 JSON 上限为 4,000 字符。换会话或换身份使用各自摘要，清除时丢弃摘要并使旧任务内容从访问路径失效。分页、字面搜索和显式引用可继续读取更早的获授权记录。个人长期记忆的自动使用留作单独设计。

正式 UI、键盘与手机交互、图表画布、旧专业工作台等价迁移、万条消息分页验收、五人容量和外部消息投递实测留给后续阶段。旧入口切流范围沿用前次规划。项目通过已授权的部署来源目录和 DE 发布表接入数据。项目文件格式沿用既有版本服务，其他格式和数据连接器继续在原入口使用。新增目录外的数据来源和对话外接工具分别排期。

## 验证证据

- PostgreSQL 16 以空库初始化至唯一 head `0007`。独立恢复了上一轮 W6 历史库的 `0006` 导出，经 `0006 → 0007` 后，14 张已有业务表的行数和内容摘要一致。
- 独立 Compose 使用现有运行镜像与最终候选源码，Nginx 使用候选路由配置。固定 HTTP 模型应答跑通空项目发现来源、导入原表、DE 发布、DA 建立基线、上传 V2、Watch 和 Dara 追问。独立座位数为 107 → 207，转换复算零模型调用。验证了跨 scope 和同 scope 两个 actor 隔离、共享网关按预期对旧 `/api/da/*` 返回 404、浏览保持未读、偏好确认重放和撤权后隐藏旧证据。
- 另一个独立 Compose 通过获准的 `gpt-6.2-sol` 中转，让普通会话及 Dara 各完成两轮。scope 暂停主动服务期间仍可续聊，四次请求共 2,512 token。后续问题本身没有提供预期标记，模型只从同一会话的前一轮获得该证据，两条会话标记没有串用。
- 第 12 轮自然续聊单独走了 12 次真模型。模型在当前问题和近期原文中均未看到第一轮标记，只从 216 字符的抽取摘要读到，并在第 12 轮回答正确。该次运行用量为 9,510 token。自动化回归另外覆盖清除历史、切换会话和切换 actor 后不带入旧摘要。两次真模型执行后仅修改了旧接口的兼容性边界。三次 Compose 验证均从各自的 PG16 查询确认飞书投递相关事件为 0。
- 按 CI 的双端选择条件分片运行全量，并逐项核对收集清单。内存 1,274 项全部通过，PG16 600 项全部通过，各含新增对话回归 8 项，均无失败、错误或跳过。旧 DA/DE、Watch 转换失败禁止使用上次成功版本、恢复及撤权后的 Inbox 移除事件、旧审批入口均随全量复验。仓库不变量检查通过。
- [脱敏验收数据](2026-12-09-dara-dialogue-backend-evidence.json)记录测试计数、HTTP 实测和迁移核对结果。原始日志、JUnit、模型输入审计材料及 HTTP 驱动保存在本机 WSL 的 `~/dara-dialogue-evidence/`。
