# Dara Harness B1b 已有产物的字节分页

2026-12-10。基线为已签收的 B1c `21c8365c177e9a1739a9e775dfd182c52bdb99a3`。在已有工件上增加字节模式，以便读到行内预览限制之后的内容。没有产物或数据库迁移。

## 接口

- 行模式继续接受 `artifact_id`、可选的行 `offset` 和 `limit`，返回格式与旧行为相同。
- 字节模式首次传 `artifact_id` 加 `byte_cursor="start"`。续页将上一页的 `next_cursor` 原样传回。可选 `byte_limit` 为严格整数 4 至 4096，默认 4096。行参数与字节参数不能混用。
- 游标采用 `b1:` 和无填充 Base64URL，负载为 canonical JSON 中的 `ref`、`sha256` 与 `offset`，解码上限 2048 bytes。偏移必须在同一内容版本的合法 UTF-8 边界上。游标用现行权限检查后读取指定产物。
- 模型所见 summary 的第一行是 JSON，包含 `start_byte`、`end_byte`（不含）、`total_bytes`、完整存储产物的 `content_sha256`、`next_cursor` 与 `eof`。下一行开始是逐字保留的正文。持久 ToolResult.data 使用同一结构，并附有 `text` 字段。完整摘要和 Runner 的常规 action 行一起返回。正文不经 JSON 转义，每 4096 bytes 最多 4096 个字符，固定字段和游标仍处于 Runner 的 8000 字符上限内。
- UTF-8 字节页不会切断字符。空产物的首个结果是空页且 EOF，失败不会返回伪造的 EOF。非法 UTF-8 为 INVALID_REQUEST。损坏快照维持现行存储错误。后续页及 cached 和 checkpoint 恢复都复核授权；使用已有 FileArtifactStore 的完整产物哈希。调用预算照常结算，未读完的最后一页继续提供非空游标，并标记未到 EOF。

## 上游实现与验证

复用 MiniMax Code 固定提交 `8928e540d8533886f13cb78687616591cc50fe4c` 的 `takeUtf8Start` 最长完整 Unicode 前缀规则。MiniMax 按 JavaScript 码点迭代并逐个编码。Dara 输入原本就是字节，先严格校验快照整体，再用 Python 严格非终态 UTF-8 解码返回已完整消费的前缀，且只允许在有效字符边界续读。移植检验覆盖 ASCII 后不完整四字节字符、恰好一枚四字节字符、中文和逐页拼接。Dara 的游标、权限、哈希验证与结果格式是现有工具上的本地契约。[固定源码](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/packages/agent-extension/src/tool-output-budget.ts) · [上游许可证](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/LICENSE)

验收范围包括真实 Runner 读取超过 100 KiB 的单行 JSON、预算只够读首页、缓存与后续页撤权、真实 Worker 有权续读与撤权阻断、私有与订阅隔离、普通 scope 分享、同源删除仍可读、损坏快照和旧行模式。定向内存与隔离 PG16 各 33 项通过，仓库与 Harness 不变量 44 项通过。阶段全量报告按最终同一 Git SHA 保存。

回退时先隐藏模型可见的字节模式提示及参数，保留能读取已经持久化的 b1 调用和 checkpoint 的内部解析路径。直接回到不支持 b1 的旧二进制会拒绝新格式待恢复的调用。

### MiniMax Code MIT notice

MIT License

Copyright (c) 2026 MiniMax Code

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
