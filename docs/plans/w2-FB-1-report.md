# W2 FB-1 验收报告

2026-12-03。基点为 origin/DaraOS 的 88596b8d4db6cceac7fee98d56ce9a4563a1877a。第一笔提交 88131d60277fa84d47f89627373ae075773347ac，负责开关、订阅修订及记忆契约。第二笔提交负责评价版本、反馈回流、静默汇总与验收记录。

## 功能与证据边界

- 客户端可显式点评、选择固定原因、改选或清空。两条写入入口共用一份评价版本。读取当前评价使用订阅的 GET /decisions，写入成功也会返回当前评价。旧客户端可省略版本号，行为回执保留既有兼容语义。
- 订阅可带 expected_version 修订。已入队任务继续使用冻结指标与阈值，新任务使用更新后的配置。过 3 天展示期且尚未结束的 EPISODE 仍可遗忘。
- silent_digest 按 scope_id 配置，默认关闭。开启后，首次读取固定当周条目，刷新与重建服务后每条仍检查当前权限。自然周按 UTC 计算。工作台前端本卡差量为 0。
- 下一次巡检收到近期提醒的反馈字段，提醒决策由模型依据当轮证据完成。验收使用真实 Runner、验证器和存储，以脚本适配器捕获送模输入。外部模型调用为 0，D2 真模型历史状态沿用原清单。

## 11 项双端验收

| 项 | 反例与实测结果 |
| --- | --- |
| 1. 显式评价优先 | 显式 useful 落库后，并发提交 ignored 状态与幂等重放，Inbox 进入 ignored，评价保持 useful / explicit、版本 1。 |
| 2. 共享版本与回滚 | 丢响应重放和迟到的不同评价均返回 409 + current，版本保持 1。两入口抢同一个 v0 只成功一个。测试让 ack 在途时另一入口获胜，确认失败的 ack 未改状态、未占提醒配额。 |
| 3. 原子改选与清空 | not_useful + irrelevant v1 改为 useful v2 时旧因清除。显式清空升为 v3，同版本空操作保持原时间和版本。原因非法与清空冲突组合均为 400。 |
| 4. 真实送模输入 | 第一次巡检的模型输入制品中 recent_notices 为空，事后逐字节不变。第二次实际送入脚本适配器的输入包含 not_useful / explicit / too_frequent / v1。 |
| 5. 在途指标一致 | 净销售额入队后改为订单数。旧任务的实际复算与模型所见阈值均为净销售额，新任务使用订单数且复算差值为 1。旧订阅版本返回 409，PATCH 的 seed 调用为 0，撤销后在途任务取消。 |
| 6. TTL 与遗忘 | 同一 EPISODE 在第 4 天普通列表不可见，历史可见。forget 后历史不可见，审计仍记录 retracted。已过期 PREFERENCE 的 forget 仍抛出 InvalidTransition。 |
| 7. 分类与冻结版本撤权 | 核验通过的模型 silent 可标 missed_alert。正常提醒、订阅静默、quiet_hours 与 dedup 压制均拒绝该标记。仅收回历史 V2 的冻结文件授权，订阅保持 active，V3 仍可见。V2 摘要与理由消失，两个标签请求均为 404。 |
| 8. UTC 周配额 | 同周并发 GET 共写 1 条周期记录。同周刷新与重建服务继续读取同一批次，对新权限逐条重检。关闭开关后返回空结构，周期记录数保持不变。周日 23:59:58 UTC 至周一 00:00 UTC 时切换周期，累计记录为 2。 |
| 9. 评价零配置副作用 | 两条入口反复提交 too_frequent，订阅对象与含历史的记忆快照完全相同，单纯评价不推进 Inbox。汇总读也未新增 EPISODE 或进入 recent_notices。 |
| 10. scope 开关与轨迹 | s1 和 s2 独立生效。未知键、字符串 "false" 与整数均触发 PolicyFileError。两端实际模型调用的 context_built 保存了对应开关。 |
| 11. 角色与分轨清单 | Proactive 经 Gateway 检索和直读 EPISODE 成功，Main 在连接器内被硬拦。清单仅提升 versioned-feedback-reasons-and-readback，挂接双端用例，结果为 8 active / 7 pending。 |

## 双端回归

在 WSL 跑 Python 3.11.15，Docker PostgreSQL 16.16。两笔新增场景用例均在内存和真实 PostgreSQL 上执行。

```bash
PYTHONPATH=src python -m harness.storage.migrate heads
python -m pytest tests/harness_runtime -q -n0 -o addopts="" -m "integration or not integration"
```

| 版本 | 非 integration（含内存） | integration | 总通过 | 失败 / 错误 / 跳过 |
| --- | ---: | ---: | ---: | ---: |
| 88596b8d | 1,000 | 380 | 1,380 | 0 / 0 / 0 |
| FB-1 | 1,016 | 396 | 1,412 | 0 / 0 / 0 |

- FB-1 全量用时 14 分 40 秒（880.19 秒）。逐项比较 JUnit 用例标识，保留 1,380 项，新增 32 项，删除 0 项。
- 基线采用此前归档的 1,380 项测试结果，实测树 231ea51980fe51c7196c7662ae8cac2f9f63f12a 与 88596b8d 只差原 INT-1 报告。FB-1 实测树为 b85c0b277a61cf31496b2f4779ef612aa8a61230，该树与 10a254bd 只差本报告的原验收记录。
- 基础契约修前 12 项失败，修后覆盖旧行为的定向回归 142 项通过。反馈和汇总修前 20 个双端用例失败，分轨自检另有 2 项如预期失败。修后兼容性定向回归 94 项通过。第一轮全量发现 4 项历史 Inbox 兼容问题，补上无关联准入记录时的未知评价，定向重跑 4 项通过。
- 迁移唯一 head 为 0006。日志与 JUnit 使用 fb1-full-final.log、fb1-full-final.xml，双端分组校验使用 fb1-integration-collection.log。

## 静态检查与差量

```text
defensive_grep_matches=0 grep_exit=1
diff_check_exit=0
outside_allowlist=0
protected_path_changes=0
```

- src/harness 新增 432 行、删除 144 行，净增 288 行。Runner 的开关快照变更为 +6 / −2 行。
- 两笔提交合计 29 个文件，新增 1,109 行、删除 151 行（含本报告）。web、prompts、旧数据 Agent 与 Alembic 迁移文件差量均为 0。

## 合并前复审收口

2026-12-04。基于 10a254bd4ce42079ebc6930d3712b543c3f5ce5c 追加一笔本地提交。经确认，调度器只增加计划生效时间的到期下界。周汇总沿用同周固定批次，晚到静默项的结转留到灰度规则确认后。

| 复审项 | 内存及 PostgreSQL 16.16 实测 |
| --- | --- |
| P1 冻结版本撤权 | V2 冻结文件撤权后，两条反馈入口返回 404，评价版本和 Inbox 状态保持原值。V3 正常复算、读取和评价。第二次实际送模的观察、记忆检索和记忆直读均过滤 V2。恢复检查点时复核保存的历史及记忆工具结果，关联权限撤销后拒绝重放。 |
| P1 在途配置一致 | v1 入队后同时改 goal、focus 和 watch，旧任务的任务目标、观测目标与焦点、版本以及复算列一致指向 v1。新任务全部使用 v2。旧数据没有快照焦点时只在同一版本复用焦点，任务目标与准入版本仍可恢复。 |
| P2 历史数据兼容 | 缺准入记录的 Inbox 条目可标为 read 或 handled，评价保持未知。已核验的静默结果同样可读，缺少评价行时禁用 missed_alert 标记。 |
| P2 定时计划修订 | 从每天 23:00 在 04:00 UTC 改为每天 02:00 后，当天 02:00 无扫描占位及准入。下一天首个有效时点准入一次，重建服务及重存相同计划均保留生效时间。 |

### 复审回归与差量

- 基于修前代码的四项复审覆盖 12 个失败断言，增补的检查点回放复现另有 6 个失败断言。首轮全量发现独立构建器未配置交付服务时的兼容问题，修复后相关 7 项定向用例通过。C6 还验证了有授权但未关联 Inbox 的既有日历 EPISODE 仍可读。新增 16 项测试，内存和 PostgreSQL 各 8 项。
- 全量采用本报告前节的测试命令。最终 1,428 项通过，其中非 integration 1,024 项、integration 404 项。失败、错误和跳过均为 0，耗时 16 分 38 秒（998.26 秒）。
- JUnit 对照保留 10a254bd 的全部 1,412 项，也保留 88596b8d 的全部 1,380 项。分轨清单为 8 active / 7 pending。
- 最终实测树为 6d4c05fccd4be5e9c3c7d07acdd116c85c8531fd，提交时只追加本报告的复审记录。全量日志为 fb1-review-verified-full.log，逐项对照见 fb1-review-compare-previous.log、fb1-review-compare-base.log。
- 迁移唯一 head 为 0006，grep 输出 defensive_grep_matches=0、grep_exit=1。受保护路径改动与未获授权的白名单外改动均为 0。本轮统计 23 个文件，新增 452 行，删除 57 行。
