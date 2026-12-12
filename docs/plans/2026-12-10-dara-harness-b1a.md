# Dara Harness B1a 长结果引用保留

B1a 基于已签收 A2 `f3d35215ae1c6139a40c33457ed31f7246aba22a`。用同一份 9,000 字符的中文和 emoji 测试摘要对比基线和新渲染，基线保留截断提示但丢失产物与 action 引用，新渲染在 8,000 字符内保留了两者。

## 范围和契约

Runner 仅对实际工具清单中的只读 `files.read`、`data.query`、`data.profile` 调整超长渲染。先为状态、已有 artifact/action/receipt 引用与截断状态留空间，再裁正文，已有错误行也使用剩余空间。旧短结果及 memory、后台结果和副作用回执保留原有渲染规则。原始 action、ToolResult、Verifier 和发布产物继续复用现有路径。

回读可用性随工具清单、撤权与剩余调用预算变化。这张卡保留事实引用和截断说明，沿用 connector 原有提示。新提示、页游标和权限恢复各自按后续卡处理。使用已扣账的 Runner/Gateway 正常链验证无 reader、只有 wrap-up、仍有普通工具调用三种状态均可找回既有引用。

当前 `files.read` 与 `data.profile` 各至多返回一个产物，`data.query` 返回 JSON 和 CSV 两个产物。三个生产者使用默认长度均为 36 个字符的产物和 action ID，当前正常返回均无 receipt。两份产物加 action、状态与截断标记及分隔符共有 160 个字符。原持久化结构本身允许其他字符串和列表长度。若骨架超出字符预算，沿用基线裁剪并记录工具名、字符数和预算，相关超限引用仍可能被裁掉。当前没有这三种生产者触发该异常的正常路径。

回退可撤除 B1a 的模型可见渲染。原始持久数据沿用现有格式，旧渲染的长摘要引用缺陷也会随回退出现。

## 源码和测试取舍

固定 MiniMax Code `8928e540d8533886f13cb78687616591cc50fe4c` 的 `packages/agent-extension/src/tool-output-budget.ts` 中，`takeUtf8Start` 保留指定预算内最长的 Unicode 前缀；`canRecoverArtifact` 则在本轮提供 reader 时允许整体替换。Dara 的 `_tool_text` 保留现有字符单位，用 Python 字符切片实现同一前缀原则。整体替换和额外读取指令没有进入 B1a，因此 reader 门控和 UTF-8 字节迭代留给各自适用的卡。原文件的首方来源为 MIT，版权为 © 2026 MiniMax Code。 [上游源码](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/packages/agent-extension/src/tool-output-budget.ts) · [MIT 许可证](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/LICENSE)

固定公开树的 agent-extension 包未发现相应测试文件，文件名检索也未发现 `tool-output-budget` 的独立测试。Dara 验收使用字符预算、Unicode 输出、真实落盘的文件产物与 action、只读工具清单、短结果、既有工具回执和恢复场景作为反例。

定向组合 213 项通过，覆盖旧 memory 和后台结果、恢复、Verifier 以及真实 Gateway 持久化的原回执。仓库和 Harness 不变量测试 44 项通过。用例使用正式工作树的 Python 环境，阶段完整 Linux 内存和 PG16 回归留待最终同一提交统一运行。
