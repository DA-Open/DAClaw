# Dara Harness A2 请求尝试与原生用量

A2 基于已签收的 A1 `239a7ea8522b78c2010a8190abb38e7f8a065f1e`。计量沿用 `DARAOS_HARNESS_MODEL_CALL_MEASUREMENT`，默认关闭。每个现有 Runner `MODEL_CALL` 可同时记录逻辑调用、实际账本处置、观察到的 HTTPX dispatch 和最终供应商原生用量。

## 可见行为

- Dara 自建 OpenAI Chat、Responses 与 Anthropic Messages SDK 客户端在原 HTTPX 客户端上追加公开事件 hooks。客户端保持原 transport、代理、TLS、limits、超时和重试。使用已安装 SDK 的受保护客户端查找接缝，找不到兼容 HTTPX 时记录 opaque。调用方注入的客户端保持 opaque。
- 每个 Runner 调用单独使用 ContextVar 和 request.extensions 关联尝试。每个 dispatch 都计入观测下界。单次事件最多保留 32 条尝试明细，超限时保留前 31 条和末条，标注明细截断。Headers 延时止于响应头到达，未到达时为空。PersonalModel 还记录其原请求边界内可直接观测的耗时与 HTTP/超时错误。
- 观测只记协议、固定类别、白名单用量和进程内 HMAC 标识。路由标识绑定 actor 与 HTTP origin，auth owner 对应当前 task 的 scope 和 actor，request ID 来自允许的响应头且受格式和长度约束。配置、URL 路径及参数、请求体、响应体和原始头值均不进入新事件。
- SDK 的解析对象能保留字段存在性，却可把字符串和布尔值转换成整数。按补卡，普通 `create` 成功返回后，核对同 collector 内最后一条已缓冲的 2xx 响应、请求/对象标识和 1 MiB 原 bytes 上限。只从这个候选读取原生字段，原业务解析仍用 SDK 返回值。Hook 阶段不读取流，候选引用在重派发、处理完成、异常和取消时释放。
- 终态原生字段已验证且可唯一关联到某个尝试时，`native_usage_attribution` 为 `terminal_attempt`。同一份用量在逻辑事件与对应尝试下均可查看，聚合应按一次计量。终态可证而尝试不唯一时为 `logical_final_unattributed`。无法核对来源时为 `unknown`。历史尝试保留未知。

## 兼容和回退

A1 旧事件中的 `transport: "unknown"` 原样可读。启用 A2 后，通常出现形如 `transport = {status: "observed", kind: "sdk", dispatch_count_lower_bound: 2, attempts: […]}` 的结构。一条 429→200 的记录中，第一条尝试带 429 和 headers 延时，第二条尝试可带终态 native；预算仍按一次 Runner 调用处理。未注入原始响应来源的 SDK 客户端始终为 opaque，原生用量未知。

关态仍完全省略 `measurement`。新版本关闭开关即可停写，现有新事件随账本保留。旧二进制读取已写入的新类型事件前需要兼容处理。Runner 之外的 `complete_text` 和 `check` 继续属于覆盖外。没有旧事件的取消或失效租约维持原可见范围。

## 来源与验证

复用现有 SDK、HTTPX 默认客户端、A1 计量契约及 PersonalModel 已有受限响应读取。固定版 Codex 的 `ModelClient` 与 MiniMax 工具输出门控没有可接到该 Python 客户端和既有预算事件的接口。本卡直接复用 SDK/HTTPX hook，在 Dara 调用边界补接缝。 [Codex 固定源码](https://github.com/openai/codex/blob/0877e1febbc0ca20649c29bc8338db6e21d0ff79/codex-rs/core/src/client.rs) · [MiniMax 固定源码](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/packages/agent-extension/src/tool-output-budget.ts)

验证使用 Python 3.13.7、OpenAI 2.54.0、Anthropic 0.125.0、HTTPX 0.29.0 和 Pydantic 2.14.4，实际 SDK 请求在 HTTPX MockTransport 截获，PersonalModel 替身位于原 transport 下方。覆盖 429 后成功、连续 timeout、200 headers 后读体失败、并发、决定终态的标识缺失与冲突、原生值转换反例、响应未缓冲与超限、取消释放和默认关态。异步 hooks、尝试数、原生字段与预算语义均有区分性断言。

定向组合 232 项通过，另有 4 项隔离 PG16 用例与 44 项不变量用例通过。429→200 仅末条包含用量。三次无响应超时、三次 200 headers 后读体失败、原始内容超限、终态冲突及不透明注入均保留用量未知。缺少唯一请求 ID 但终态可证时只保留逻辑终态用量。

本地使用真实 Chat SDK 与 MockTransport 测量额外开销。每种合成响应大小交替开关，预热 8 对，记录 60 对从 Runner 入口到事件返回的配对耗时。322 字节回执的开关差值中位数为 0.343 ms、P95 为 1.258 ms。131,394 字节回执分别为 0.356 ms、1.110 ms。该采样覆盖新事件构造与终态解析，用于估计本机额外开销。真实网络延迟、供应商费用与缓存收益未测。
