# Harness 产品评测适配

此入口通过 Harness 的 FastAPI、受控账号、原项目或普通聊天、Worker、Verifier 和会话读取拿到产物。每题使用独立内存数据仓库和私有临时存储，自带样本是小型合成验收。它保留产品权限、工具、任务预算和发布门槛。

## 离线合成验收

在仓库根使用已安装项目依赖的 Python。PowerShell 下运行：

```powershell
$env:PYTHONPATH = 'src;.'
python -m environments.benchmarks.harness_product run --demo --output <新目录>
python -m environments.benchmarks.harness_product score --run <新目录> --key environments/benchmarks/harness_product/demo-oracle.json --output <验收JSON>
```

两个命令分开。先执行时不加载评分文件，也不接收评分参数。合成题包括两次真实项目报告（一次串联 DE→DA）、错误引文、工具拒绝、SQLite 不支持、历史取证、模型失败后的原会话重试以及证据不足。结果按八题一次计入分母；同一题的产品重试在内部明细保留。合成评分仅核对契约行为，`model_score` 保留空值。

评分键优先用 `suite/id`，例如 `dacomp-da/seats-direct`。旧单独 ID 在两套题没有同名项时仍可读取。两套题出现同名且评分文件给出未限定套题的 ID 时，评分会拒绝写入。

## DAComp-DA 产品轨

评测员准备本题明确可读的数据根和 JSON 数组。示例输入：

```json
[{"task_id":"local-case","question":"Which month has the highest verified sales?","files":["sales.csv"]}]
```

文件是数据根下的显式 basename，最多 12 项、总计 16 MiB，只接受 CSV、Parquet 和 XLSX。添加独立的 `transform` 文本可走原项目 DE→DA 两阶段入口；否则按普通项目分析消息执行。产品当前不对 SQLite 做自动转换；原格式为 SQLite 的题以 `unsupported` 计入。报告经原流程验证、可在原会话找到、并经正常授权 artifact 下载后才可记为交付。任务的工具动作、被拒尝试、验证、产物 SHA-256 和同会话回复均保留。

官方容器、SQLite 约束和原裁判维持在 [DAComp-DA 旧评测工具](../dacomp_da/README.md)。产品轨不把报告、轨迹和版本差异声明成官方分数。

## LongMemEval 产品适配轨

输入按公开格式读取 `question_id`、`question`、`question_date`、`haystack_dates` 和 `haystack_sessions`。每个会话保留提供的日期、顺序和由 `role`、`content` 构成的真实历史。舍弃 `answer`、`answer_session_ids`、原会话 ID、`has_answer` 和其他非白名单字段。正常聊天接收的是明确标为引用资料的一条带日期历史和问题，不模拟逐轮历史入库、长期记忆检索或历史时钟。完整引用超过 8000 字或 20 会话会明确计为 `unsupported`，不截断或按标注挑选。官方完整数据通常无法在这个轨直接运行。

`hypotheses.jsonl` 按两键格式输出 `question_id` 与实际可见会话的 `hypothesis`。若 API 标记正文为节选，读取该消息的完整正文入口，只有读取成功后才记为交付。未交付行保留空 hypothesis，原因查原结果。当前没有官方裁判分数。 [上游输入及输出定义](https://github.com/xiaowu0162/LongMemEval/blob/main/README.md#-dataset-format)

## 使用回环模型增跑

默认演示使用脚本模型。只有明确提供输入、模型和数字回环 URL，才经产品 OpenAI Chat SDK 向本机兼容模型发请求。例如以已经就绪、无外部转发的本机模型为目标：

```powershell
python -m environments.benchmarks.harness_product run --suite dacomp-da --input workload.json --data-root <数据根> --loopback-url http://127.0.0.1:55001/v1 --model local-model --max-cases 10 --max-calls 8 --retries 1 --output <新目录>
```

LongMemEval 选择 `--suite longmemeval`，省略 `--data-root`。模型调用限制覆盖该题的两阶段或重试，产品任务仍有工具、时间和 token 上限。`--retries` 只对独立消息遇到可重试的模型失败时使用原消息重试，DE→DA 工作流不额外重投。SDK 禁重定向、禁环境代理和 SDK 内重试，只使用无密钥的本机测试标记。回执分列适配器调用、MODEL_CALL 事件、任务预算、模型错误、注册动作、可追踪工具拒绝、耗时和显式重试。未交付按终态分类，例如发生工具拒绝后因预算耗尽的任务记失败，拒绝次数仍记录。无法从系统取得实际账单，`cost_usd` 恒为空。报告和回复留在指定输出目录，输入只用合成或获准资料。

`run.json` 保存提交、当前受跟踪 Harness 变更摘要、适配脚本摘要和运行参数；推荐在干净固定提交和相同依赖环境复跑。运行 ID、实时时间、模型输入的原始哈希会因产品任务 ID 不同而变化；可重复核对状态、分母、能力与成本语义以及可见结果。
