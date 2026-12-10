# Dara Harness A1 模型调用与预算计量

A1 基于 G0 签收提交 `afb412f085b40c194061d5d74bbca6935d979c6e`。同一 `MODEL_CALL` 事件增加一个可选的 `measurement`，用于核对 Runner 调用时的估计和账本实际处理。无供应商回复时，原 `usage` 可能是零，而账本已按预留额度结算。两者保留各自含义。

## 计量字段

| 字段 | 取值来源 |
| --- | --- |
| `coverage` | `runner_next_step`。事件自身已有 task、attempt 和 call ID。 |
| `logical` | 调用开始的 UTC 时间和单调计时，记录成功、模型错误或适配器意外异常。异常分类使用固定标签。 |
| `budget` | `ModelBudget.settle/release` 返回的实际账本记录。保留 `reserved` 与 `settled`，并标注 `adapter_usage`、`reserved_on_no_response`、`released` 或 `unknown`。 |
| `estimate` | 既有 `context_sizes` 输入估计和原有图像额度。当前适配器接口只返回聚合 `Usage`，其估计来源在 A1 标为未知。 |
| `native_usage` | 类型化的协议和字段状态。A1 执行时保持 `unknown`。合成的可观测回执覆盖 `reported`、`absent`、`invalid`，其中显式零是合法计数，null、非整数和负数分别标明原因。 |
| `transport` | `unknown`。由后续计量卡单独采集。 |

原生计数仅允许协议白名单。Chat 记录 `prompt_tokens`、`completion_tokens`、`prompt_tokens_details.cached_tokens`、`completion_tokens_details.reasoning_tokens`。Responses 记录 `input_tokens`、`output_tokens`、`input_tokens_details.cached_tokens`、`output_tokens_details.reasoning_tokens`。Anthropic 记录 `input_tokens`、`output_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`。输入总量与缓存子项分别保留。供应商自定义计数需要先验证其映射。

## 兼容示例与回退

默认关闭，或设置 `DARAOS_HARNESS_MODEL_CALL_MEASUREMENT=off`。旧事件的字段和空值保留，`measurement` 整个键省略。设置 `DARAOS_HARNESS_MODEL_CALL_MEASUREMENT=on` 后，新事件可带该字段。下面摘自一次本地合成的无响应调用，仅保留本例相关的字段。

```json
{
  "usage": {"model_calls": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0},
  "measurement": {
    "version": 1,
    "coverage": "runner_next_step",
    "budget": {
      "status": "settled",
      "source": "reserved_on_no_response",
      "reserved": {"model_calls": 1, "tool_calls": 0, "input_tokens": 683, "output_tokens": 1024},
      "settled": {"model_calls": 1, "tool_calls": 0, "input_tokens": 683, "output_tokens": 1024}
    },
    "native_usage": {"status": "unknown", "protocol": null, "fields": {}},
    "transport": "unknown"
  }
}
```

PersonalModel 的超时仍走原有释放分支，`budget.status` 为 `released`，`budget.settled` 为 null。计量自身失败时保留主事件与账本，并记录 `diagnostic_gap: measurement_unavailable`。取消、失效租约或事件写入前终止仍可能没有 `MODEL_CALL`。独立的 `complete_text` 和 `check` 不属于 Runner 覆盖范围。

旧记录和 checkpoint 可由当前代码读取。回退使用新版并关闭开关，停写新字段。启用后已写的事件保留计量数据，使用旧版严格类型读取这些事件之前需要先处理数据兼容。

## 实现来源与验收

复用 Dara 的 `ModelCallRecord`、`Usage`、`UsageReservation`、`ModelBudget` 和 `context_sizes`。从已归档草稿保留按协议读取白名单字段的做法，改为显式类型和严格状态。固定版 Codex 的 `ModelClient` 负责客户端使用量归属及会话状态，MiniMax 的 `canRecoverArtifact` 处理工具结果回读门控。两者都没有可插入 Dara 现有 Runner 与 PostgreSQL 预算结算接口的实现，本卡没有移植上游代码。 [Codex 固定源码](https://github.com/openai/codex/blob/0877e1febbc0ca20649c29bc8338db6e21d0ff79/codex-rs/core/src/client.rs) · [MiniMax 固定源码](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/packages/agent-extension/src/tool-output-budget.ts)

- G0 同一安装环境的既有定向组 64 项通过。A1 定向组 196 项通过，覆盖默认关闭与开启的真实 API/Worker 入口、预算结算、保守预留、释放、PersonalModel HTTP 替身超时、诊断缺失、旧 checkpoint、适配器及轨迹读取。
- 隔离 PG16 定向 4 项通过，覆盖开启和关闭状态的 API/Worker 事件持久化，及共享预算预留和暂停时的在途结算。静态不变量与 44 项仓库/Harness 不变量用例通过。
- 验证使用正式工作树的 editable 安装、Python 3.13.7 和项目元数据，测试进程均指定 `-n0`。观测只使用本地合成输入与替身，供应商原生回报和实际请求尝试留给 A2。
