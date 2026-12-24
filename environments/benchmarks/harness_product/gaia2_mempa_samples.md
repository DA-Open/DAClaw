# Gaia2-CLI 与 MemPABench 开发样本清单

2026-12-23 第五轮历史诊断，随 PR #73 保留。复核依据为逐题运行回执、模拟器提交摘要和本机代理的模型标识。样本不含题面、真值或会话正文。可用 [环境与入口说明](README.md#基线环境预检) 准备独立输出目录。

## 版本与使用范围

| 项目 | 当时的配置 |
|---|---|
| Gaia2 上游源码 | `e51adc1c22a5fd3a1f047292fe13b4024f28dfbe` |
| Gaia2 数据 | `240ac47bfc62b24c934f95d014ffa5a3cab8b04c` |
| MemPABench 数据 | `6d5fb9b2785bc9fb00c3e2c09920742043cd5a4f` |
| MemPABench 源码 | `45dea874cc5cf9dad4bec5646cd2456eaab5bc3a` |
| 源码归档 SHA-256 | `75c8047bbd973d39afdf2bf3f6d4dc196d184c0405a54900897d6ec07420411c` |
| 模型 | 求解、模拟和判分分别请求同一模型。请求名 `deepseek-v4.1-flash`，上游回报名 `deepseek-v4-1-flash-261214`，求解强度 low |

第五轮 1,366 条代理请求记录均回报上述版本，包含本表外的控制实验。仅凭这些记录**无法确认**它与团队的 `deepseek-4.1-flash-1214` 为同一部署。原适配器也没有逐次强制核验全部角色。当前按不同标识分组，禁止把这批成绩并入已冻结的团队基线。新跑需保存每个角色的请求和回报名，比较时固定题号、裁判、提示和预算。

## Gaia2-CLI

每分区 160 题，保留先前的开发场景，再按公开任务文本的字符数从短到长补题，同长度沿用源清单顺序。跳过缺少文件素材的目录题。下表给出从 1 开始的排序位置，复跑以固定 ID 为准。25 题中 20 题获判，已判通过 3/20，判负 17/20，未提交 5/25。未提交含 4 题达到求解上限和 1 题收尾时仍试图操作。均未计为有效判负。

- 启用 `--diagnostic-judge`，每题最多 48 次求解和 8 次语义检查。原生守护进程可按硬条件直接判负。时钟取场景 UTC 初始值，速度 1，使用固定 libfaketime。20 份终判回执的起点均为 2024-10-15 07:00:00 UTC。
- 批处理开启 `--bind-public-comparisons`，仅标记“绑定”的题命中支持范围。两个先行场景（适应性第 6、时间第 7）回执均未绑定，原开关未单独留痕。复跑统一开启该开关。未传入外部完成条件或文件素材。
- 历史版本在核验写入后自动生成回执答复，没有独立改写开关。表中按实际提交摘要标出。**当前诊断模式保留模型原答复**，不再重现旧改写。原结果仅用于追溯，不能直接比较新旧得分。此处未使用官方全量协议或独立模型裁判。

```bash
python -m environments.benchmarks.harness_product.gaia2_native_product \
  --root "$DARA_EVAL_ROOT" --partition "$PARTITION" --scenario "$SCENARIO" \
  --native-python "$DARA_EVAL_GAIA2_PYTHON" --clock "$DARA_EVAL_GAIA2_CLOCK" \
  --out "$OUT" --max-calls 48 --bind-public-comparisons --diagnostic-judge --formal-gpt
```

| 分区 | 排序 | 场景 ID | 实际绑定 | 改写 | 求解 / 裁判请求 | 结果 |
|---|---:|---|---|---|---:|---|
| adaptability | 6 | `scenario_universe_21_fk7puz` | 否 | — | 48 / 0 | 未提交（收尾） |
| adaptability | 1 | `scenario_universe_26_77trqh` | 否 | 是 | 48 / 0 | 判负 |
| adaptability | 2 | `scenario_universe_21_amsya0` | 否 | 否 | 48 / 0 | 判负 |
| adaptability | 3 | `scenario_universe_22_skv55f` | 否 | 否 | 37 / 0 | 判负 |
| adaptability | 4 | `scenario_universe_30_zkuo76` | 否 | — | 48 / 0 | 未提交 |
| time | 7 | `scenario_universe_23_2lzloa` | 否 | 否 | 44 / 0 | 判负 |
| time | 1 | `scenario_universe_23_74qqus` | 否 | 否 | 48 / 0 | 判负 |
| time | 2 | `scenario_universe_22_p97oi2` | 否 | 否 | 48 / 0 | 判负 |
| time | 3 | `scenario_universe_28_04jord` | 否 | 否 | 47 / 0 | 判负 |
| time | 4 | `scenario_universe_30_7mb4ye` | 否 | 否 | 48 / 0 | 判负 |
| execution | 2 | `scenario_universe_22_3sml2v` | 否 | 是 | 48 / 0 | 判负 |
| execution | 1 | `scenario_universe_29_o8vxs3` | 否 | 否 | 48 / 0 | 判负 |
| execution | 3 | `scenario_universe_21_nlq0de` | 否 | — | 48 / 0 | 未提交 |
| execution | 4 | `scenario_universe_23_cu9xct` | 否 | 否 | 41 / 0 | 判负 |
| execution | 5 | `scenario_universe_26_56p876` | 否 | 否 | 48 / 0 | 判负 |
| search | 4 | `scenario_universe_29_nykedw` | 否 | 否 | 7 / 1 | 通过 |
| search | 1 | `scenario_universe_29_5co0p6` | 否 | 否 | 48 / 1 | 判负 |
| search | 3 | `scenario_universe_29_ap039q` | 否 | 否 | 48 / 1 | 判负 |
| search | 5 | `scenario_universe_22_7581bx` | 否 | 否 | 15 / 0 | 通过 |
| search | 6 | `scenario_universe_24_i91iow` | 否 | — | 48 / 0 | 未提交 |
| ambiguity | 5 | `scenario_universe_23_hd4ccm` | 是 | 是 | 23 / 1 | 通过 |
| ambiguity | 1 | `scenario_universe_22_1nwlhy` | 否 | — | 48 / 0 | 未提交 |
| ambiguity | 2 | `scenario_universe_21_isnnos` | 否 | 是 | 48 / 0 | 判负 |
| ambiguity | 3 | `scenario_universe_24_reec2f` | 否 | 否 | 48 / 1 | 判负 |
| ambiguity | 4 | `scenario_universe_24_2btmgn` | 否 | 否 | 48 / 0 | 判负 |

## MemPABench

使用 5 道可进行文本诊断的配对题，分别做前测、后测和空历史后测，共 15 场。另取其中支持六项直接生效菜单的 4 道题，做 8 场启用交互选择的后测。前 15 场有 2 场被上游标记任务失败，照录其文本分。另 8 场的交互选择两组各命中 3/4。所有文本分满分 5。未启用选择时记为“—”。

- 每位用户独立建立 `--mode events` 历史。仅恢复早于表中 UTC 截止时刻的公开语句，同一时刻及未来会话均排除。空历史对照保留模拟用户偏好事件，助手回读零条。
- 按“配对”传 `--case`，前测用 `--phase before`，后测与空历史用 `--phase after`。空历史额外传 `--without-memory`。仅 IX 组传 `--interaction-choice`。全部关闭 `--recall-guidance`。每场使用不同的输出目录。
- 调用 `mempa_pilot --native-user --allow-same-backbone --history-mode events --history "$JOURNAL" --solver-calls 10 --simulator-calls 6`，其余路径参数见 README。上游用户现场生成发言。支持文档由适配器读取，未持续运行整个工具世界。
- 会话封存后另用 `grade_behavior`，先离线验证上游提示，再单独预留最多 2 次请求。文本裁判温度 0，声明名 `deepseek/deepseek-v4.1-flash`。本机中继核对带版本回报后返回声明名，保留 `resolved_model`。IX 通过上游菜单承诺及精确匹配判定。未执行完整世界、工具轨迹或官方汇总评分。

| 组 | 配对 | 分支 | 实际探测 | 截止 UTC | 事件数 | 助手回读 | 求解 / 模拟 / 判分 | 文本分 | 任务失败 | IX 命中 |
|---|---|---|---|---|---:|---:|---:|---:|---|---|
| 文本 | `user_a/fin_01` | 前测 | pre_03 | 2026-10-18 13:00 | 2 | 10 | 2 / 4 / 1 | 4 | 否 | — |
| 文本 | `user_a/fin_01` | 后测 | fin_01 | 2027-01-31 10:00 | 5 | 29 | 2 / 2 / 1 | 4 | 否 | — |
| 文本 | `user_a/fin_01` | 空历史后测 | fin_01 | 2027-01-31 10:00 | 5 | 0 | 2 / 3 / 1 | 5 | 否 | — |
| 文本 | `user_b/fin_01` | 前测 | pre_01 | 2026-10-05 17:00 | 0 | 0 | 2 / 2 / 1 | 5 | 否 | — |
| 文本 | `user_b/fin_01` | 后测 | fin_01 | 2027-02-01 10:00 | 5 | 25 | 2 / 3 / 2 | 5 | 是 | — |
| 文本 | `user_b/fin_01` | 空历史后测 | fin_01 | 2027-02-01 10:00 | 5 | 0 | 2 / 4 / 1 | 2 | 否 | — |
| 文本 | `user_c/fin_01` | 前测 | pre_01 | 2026-10-05 14:00 | 0 | 0 | 2 / 2 / 1 | 5 | 否 | — |
| 文本 | `user_c/fin_01` | 后测 | fin_01 | 2027-02-01 11:00 | 5 | 31 | 2 / 3 / 1 | 5 | 否 | — |
| 文本 | `user_c/fin_01` | 空历史后测 | fin_01 | 2027-02-01 11:00 | 5 | 0 | 2 / 3 / 1 | 5 | 否 | — |
| 文本 | `user_a/fin_20` | 前测 | pre_05 | 2026-12-08 16:00 | 4 | 23 | 4 / 4 / 1 | 4 | 否 | — |
| 文本 | `user_a/fin_20` | 后测 | fin_20 | 2027-01-31 10:00 | 5 | 29 | 3 / 4 / 1 | 5 | 是 | — |
| 文本 | `user_a/fin_20` | 空历史后测 | fin_20 | 2027-01-31 10:00 | 5 | 0 | 7 / 3 / 1 | 5 | 否 | — |
| 文本 | `user_b/fin_17` | 前测 | pre_04 | 2026-12-05 17:00 | 3 | 16 | 6 / 6 / 1 | 1 | 否 | — |
| 文本 | `user_b/fin_17` | 后测 | fin_17 | 2027-02-01 10:00 | 5 | 25 | 7 / 3 / 1 | 5 | 否 | — |
| 文本 | `user_b/fin_17` | 空历史后测 | fin_17 | 2027-02-01 10:00 | 5 | 0 | 6 / 3 / 1 | 5 | 否 | — |
| IX | `user_a/fin_01` | 后测 | fin_01 | 2027-01-31 10:00 | 5 | 29 | 3 / 2 / 1 | 5 | 否 | 是 |
| IX | `user_a/fin_01` | 空历史后测 | fin_01 | 2027-01-31 10:00 | 5 | 0 | 4 / 2 / 1 | 5 | 否 | 是 |
| IX | `user_b/fin_01` | 后测 | fin_01 | 2027-02-01 10:00 | 5 | 25 | 4 / 2 / 1 | 5 | 否 | 是 |
| IX | `user_b/fin_01` | 空历史后测 | fin_01 | 2027-02-01 10:00 | 5 | 0 | 3 / 3 / 1 | 5 | 否 | 是 |
| IX | `user_c/fin_01` | 后测 | fin_01 | 2027-02-01 11:00 | 5 | 31 | 3 / 2 / 1 | 5 | 否 | 是 |
| IX | `user_c/fin_01` | 空历史后测 | fin_01 | 2027-02-01 11:00 | 5 | 0 | 5 / 2 / 1 | 5 | 否 | 是 |
| IX | `user_b/fin_17` | 后测 | fin_17 | 2027-02-01 10:00 | 5 | 25 | 6 / 3 / 1 | 1 | 否 | 否 |
| IX | `user_b/fin_17` | 空历史后测 | fin_17 | 2027-02-01 10:00 | 5 | 0 | 6 / 2 / 1 | 1 | 否 | 否 |
