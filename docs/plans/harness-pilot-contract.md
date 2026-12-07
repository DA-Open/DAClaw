# Harness 首轮试用契约

分析订阅支持 `source_changed` 事件和 C7 定时巡检。日历订阅由 Scheduler 调度。

`analysis_watch@1` 仅允许监测恰好返回一行的查询中的数值列，C6 既有分析订阅均选择数值列。隔离测试用户的 `PilotClock` 时钟文件只允许单调向前推进，禁止回拨。

| 入口 | 输入和结果 |
| --- | --- |
| Main 模型 `artifacts.read` | 允许任务产物和当前任务中间产物。订阅产物必须匹配成功任务和通过核验的正式结果。授权有效时可显式读取历史正式结果。系统内部空 `task_id` 产物仅由 Harness 内部访问。 |
| 待看区、自动指针和 `mention` | 有权访问且仍有效的复算失败始终进入待看区。免打扰期间可主动查询，暂停自动指针与提醒占位。免打扰结束后按未读和去重判断。订阅 `silent` 时产生的失败保留在待看区，始终暂停主动提醒。撤销或撤权后隐藏。 |
| 待看 `ack` | `pending` 可前进到 `read`、`handled` 或 `ignored`，`read` 可前进到两种终态之一。反向、终态互转或对 `cancelled` 条目的请求返回 HTTP 409，状态与评价均保留。有效条目可仅提交显式 `label`，也可带当前 `status` 补评或改评。同状态 ack 返回 200，显式评价优先于行为评价。 |
| 数据版本 | 现有授权数据路径作为逻辑身份。每次登记的物理版本按 scope、身份和 revision 固定，SHA-256 用于验证内容。重试同一个登记不产生新事件。复算和核验读取入队时冻结的源组合和基线。只将仍匹配当前版本的结果用于提醒。 |
| 暂停与共享预算 | 订阅、scope 和全局暂停覆盖出队、工具、主动提醒和下一次模型调用。跨任务额度使用 UTC 日内的已结算 token 与未结算预留。额度不足时保留失败原因，在途调用继续结算。 |
| 工作台 | 通过同源 `/api/harness` 提交任务。重试同一提交时复用 `Idempotency-Key`。刷新使用任务快照和独立 SSE 游标恢复。切换身份时关闭旧请求和事件流，清理旧身份的会话数据。 |

运行验收使用独立测试数据库、共享绝对路径、一个 API、一个前台 Worker、一个后台 Worker 和一个 Scheduler。部署、权限目录和备份命令见 `docker/harness/README.md`。

默认 Compose 在 `59b142f6` 的 4 vCPU / 8 GiB 环境中未通过冻结的五人负载，未放行该负载灰度。前台排队 P95 为 42.83 秒，门槛为 5 秒。后台排队 P95 为 88.72 秒，门槛为 30 秒。结论适用于该默认拓扑和实测负载，复测条件见 [部署 README 的五人实测](../../docker/harness/README.md#五人灰度实测)。

W7 的 `6ead145e` 在同一 4 vCPU / 8 GiB 冻结负载上实测三档，均未达到五人灰度门槛。使用 3 个前台 Worker、2 个后台 Worker 和 3 个解析槽的 C 档完成 120/120 后台检查，前后台排队 P95 为 10.75 秒和 32.95 秒，3 个前台任务因全局模型并发额度失败。五人灰度仍需按原负载独立达标。[W7 三档实测](../../docker/harness/README.md#w7-冻结负载复测)

版本上传后，无定时订阅可立即进入复算准入。定时订阅在 cron 到期时只检查已登记并发生内容变化的版本，整个源组合都已登记时才能冻结复算输入。同一订阅的同一版本在重复巡检或重启后沿用原准入记录。已登记的源通过 `PUT /datasets/versions` 发布变更。直接修改逻辑路径的文件不会影响复算。源集合尚无版本登记时，继续使用 C7 的原路径摘要检查。

## 转换、下游分析与手动检查

先通过 `PUT /datasets/versions` 登记源的原始字节，再用 `POST /tasks` 提交 `data_transform@1`。在 `input_refs` 中用 `file:` 指定登记过的逻辑路径。转换任务锁定创建时的输入 revision。成功任务的转换清单给出已发布的派生逻辑名、Parquet 版本和来源。后续 `data_analysis@4`、`data_analysis@5` 或 Watch 使用该逻辑名。

用 `POST /data-transforms/{task_id}/register` 将当前成功的结果登记为自动转换链。登记后，上传任一输入会按锁定的 SQL、参数和源映射重跑整个输入组合。单次任务的结果可以作为固定快照保存。恢复后的 Parquet 即使字节相同，也会登记覆盖本轮输入的 revision 和血缘。

`POST /subscriptions/{subscription_id}/check` 检查一个已授权的 `analysis_watch@1`。上游处理中或已失败时返回 `upstream_transform_pending` 或 `upstream_transform_failed`，并给出当前输入和最近成功版。多级转换会指向实际失败的上游任务。定时检查使用同样的版本约束，当前授权不足时停止显示上游详情。

转换失败摘要关联真实失败任务，同一转换链和输入版本组合只有一条当前摘要。可通过 Inbox 列表、快照或增量读取。现有 `GET /inbox/{id}/result` 和 `POST /inbox/{id}/ack` 支持查看、已读、处理、忽略和评价。授权撤销或覆盖当前输入的新版本发布后，增量发出只含 ID 和版本的移除。

## 给 FACT 绑定项目数据源

`data_analysis@5` 按已授权的逻辑数据源集合查找项目 FACT。将文件放到 `/data` 并授予路径权限后，调用方还需在同一 scope 登记数据版本。用带 `Idempotency-Key` 的 `PUT /datasets/versions` 提交文件原始字节，查询参数 `source_path` 使用容器内的逻辑路径。收到 HTTP 202 后，用 `POST /memories` 创建 `kind: "fact"`，把整个项目数据源集合放入 `source_refs`。路径引用使用 `file:` 前缀。集合中存在未登记或无权读取的路径时，绑定返回 HTTP 400，错误消息为 `fact source_refs are unavailable`。

以下示例为只有一个数据源的项目登记版本并绑定 FACT。工作台入口下的 `HARNESS_URL` 包含 `/api/harness`，两次请求使用同一身份令牌。

```sh
curl -X PUT "$HARNESS_URL/datasets/versions?source_path=/data/retail/sales.csv" \
  -H "Authorization: Bearer $HARNESS_TOKEN" -H 'Idempotency-Key: sales-v1' \
  -H 'Content-Type: application/octet-stream' --data-binary @sales.csv
curl -X POST "$HARNESS_URL/memories" \
  -H "Authorization: Bearer $HARNESS_TOKEN" -H 'Content-Type: application/json' \
  --data '{"kind":"fact","text":"净销售额为毛销售额扣除退款","summary":"净销口径","source_refs":["file:/data/retail/sales.csv"]}'
```

第二步成功返回 HTTP 201。服务将记录关联到逻辑数据源集合，同一集合发布后续版本时仍可使用这条 FACT。
