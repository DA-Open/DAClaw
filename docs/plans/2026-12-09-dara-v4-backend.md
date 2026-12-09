# Dara v4 前端接线

本轮以 #60 的会话后端为基础。网关前缀为 `/api/harness`，身份取自服务端令牌。普通会话、项目会话和个人 Dara 共用消息接口。部署本轮 API、Worker 和 Scheduler 前，先将数据库升级到 `0008`。

| 页面操作 | 前端调用与显示 |
| --- | --- |
| 选择技能 | 从 `GET /dialogue/skills` 读取内置能力、模式和当前身份的可用状态。消息传 `skills`。省略时冻结该模式的可用默认项；显式空数组只执行该模式的基础能力，如表格查询。选图表时传 `charts`。页面应显示服务端实际接受的技能。 |
| 在普通聊天或 Dara 拖文件 | 先向 `POST /conversations/{cid}/attachments?filename=...` 发送二进制正文和幂等键，再将返回的 ID 放入消息的 `attachment_ids`。表格选 `analysis` 或 `transform`，截图选 `text` 和 `image_read`。独立项目文件可用 `POST /projects/{pid}/uploads`，后续选返回的 `source_id`。 |
| 发出本轮后补一句 | 默认继续走普通消息接口，新轮在同一会话排队。补充当前轮用 `POST /conversations/{cid}/messages/{user_message_id}/supplement`，带新幂等键。页面收到成功回执才显示已补充。若 Worker 已领取，保留草稿，提示“本轮已开始处理，可排为下一条”。 |
| 原表、整理结果、节点详情 | 原表可直接发起 DA。单做 DE 用 `transform`。一键 DE + DA 用 `POST /conversations/{cid}/data-workflows`，提交 `transform`、`analysis` 和 `source_ids` 或 `attachment_ids`；可分别传 `transform_skills`、`analysis_skills`。从 `GET /conversations/{cid}/data-workflows/{id}` 读取两阶段状态、冻结版本和结果。项目表用 `/projects/{pid}/sources/{sid}`，普通聊天或 Dara 的表附件用 `/conversations/{cid}/attachments/{aid}`。在对应路径后调用 `POST /preview` 得到异步任务，调用 `GET /lineage` 读取 SQL 节点及样本。旧转换缺少样本时显示“该版本未记录样本”。 |
| 侧栏置顶和删除 | 项目、会话各有 `PUT .../{id}/pin` 与 `DELETE .../{id}`。删除前确认；服务端删除成功后更新最近、项目与置顶列表。Dara 采用原有的清除历史操作。 |
| 身份、偏好与个人暂停 | `GET/PATCH /me` 管理显示名称和个人记忆使用设置，`GET /me/memory` 读取本人的已确认项与候选项。提醒开关接 `PUT /me/proactive-pause`。灰度用户仍使用各自令牌。 |
| 在 Dara 里取消某个关注 | 用 `GET /me/watches` 展示本人指标和项目。多项匹配时请用户选择。对准确的订阅发起 `revoke` 提议，经本人确认后执行。点赞、点踩、原因与版本冲突沿用消息反馈接口。 |
| Dara 主动提醒与飞书 | 列表通过 `GET /conversations/dara` 进入本人会话，按消息增量游标更新同一提醒卡片及其飞书投递状态。派发由后台调度，页面刷新、查看、普通问答均不触发外发。部署绑定参见 [Harness 部署说明](../../docker/harness/README.md)。 |

表附件上限为 16 MiB。XLSX 使用第一张可见工作表，表头须非空且唯一，公式读取已保存的缓存值。PNG、JPEG、WebP 截图限单帧、4 MiB、1,200 万像素。截图解读需要兼容的模型，在 Compose 中设置 `HARNESS_VISION_ENABLED=1` 后应同时重载 API 与前台 Worker。为图片配置的模型会收到用户选给本轮的图像，上传本身仅保存附件。前端应在发送前展示可用状态及真实用途。DE + DA 的失败状态归属于具体阶段；只有读到发行版本及成功的下游结果，才显示“分析完成”。

用户在 Dara 只看消息列表、角标或进行普通追问时，可以正常收到符合提醒策略的飞书私聊。若派发前已显式打开提醒详情、标记处理或忽略，调度器沿用跨渠道去重规则。卡片按实际回执显示投递状态。

## 双渠道实测

独立 PostgreSQL 16 环境中，正式 HTTP API 登记两版合成台账，固定模型应答配合 Worker 和 Scheduler 生成一条可投递的 Watch 提醒。Chromium 在个人 Dara 消息接口看见卡片后，飞书适配器向已匹配历史收件摘要的本人单聊发送一次。线上只读回查的消息与草稿一致，回执关联同一 Inbox 条目；重开浏览器后同一卡片显示成功，重复调度未二次外发。同一工作区的对照账号看不到卡片。此次验证的是单条真实机器人投递、浏览器读数与隔离；未采集人工已读或五人负载数据。
