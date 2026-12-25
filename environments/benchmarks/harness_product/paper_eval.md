# 用 Dara 跑 GDPval、PersonaMem-v3 和 MiuLifeBench Lite

在仓库根运行。已有题库时直接做环境检查。该入口面向研究人员，和桌面端原有的单样本入口分开。每道题创建独立的 Dara 会话和内存仓库，不接生产数据库。无需启动桌面端、Docker、WSL、GPU 或旧版 Atropos 训练环境。

[开发基线与复跑题号](paper_baseline.md)列出已判题、未交卷题、两次原件重判及各套复跑额度。仅用于人工核对，不要将成绩表、裁判记录或历史答复传入求解器。

## 判分前的核验

文档裁判、MiuLife 模拟用户和裁判会在转发前核对请求名和回报名。回报名缺失、错误，或 `resolved_model` 与预期冲突时，已发出的请求仍计入预算，停止该角色的后续请求，保留未判或未完成状态。文档裁判的回执保存在 `judge-usage.jsonl` 或 `judge-failures.jsonl`，MiuLife 的回执保存在 `native_measurements`。核对每条 `model_receipt` 的 requested、expected、reported、resolved 和 matched。

DeepSeek 若仅回显 `deepseek-flash`，允许完成开发诊断，`version_verified` 为 false。只有带版本的模型名或匹配的解析版本才能证明该次角色调用的版本。求解端仍使用滚动别名，故整次运行的 `release_verified` 为 false。团队冻结对照前还需留存求解、模拟用户和裁判的实际部署证据。

GDPval 在提交记录中保存本题每个参考文件的 SHA-256，单独调用 `grade` 也会在发起裁判请求前核对。重判老答卷时必须能验证完整固定来源清单，文件缺失或不一致时先恢复原版题库。

## 准备环境

本机验证使用 Windows、Python 3.13、Node.js 24 和 uv。Linux 把 Python 路径换成 `.venv/bin/python`，将 PYTHONPATH 设为 `src:.`。MiuLife 用 PATH 中的 Node，或将 `DARA_EVAL_NODE` 设为 Node 24 可执行文件的绝对路径。

```powershell
uv venv .venv --python 3.13
$py = '.\.venv\Scripts\python.exe'
uv pip install --python $py -r pyproject.toml --extra harness --extra harness-windows --extra dev -r environments/benchmarks/harness_product/requirements-eval.txt
uv pip check --python $py
```

## 题库与离线检查

以下命令的路径按实际存放位置修改。题库在代码目录外。下载命令只需在缺少数据时运行，可以加 `--suite gdpval` 限定一套。涉及公开数据的使用和分享应遵照各自许可，尤其是 PersonaMem-v3 的非商业使用条款。

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONPATH = 'src;.'
$env:PYTHONUTF8 = '1'
$bank = 'E:\Dara-Benchmarks'
$module = 'environments.benchmarks.harness_product.paper_eval'
# 已有题库跳过下一行。下载访问 Hugging Face 与 GitHub，不调用模型。
& $py -m environments.benchmarks.harness_product.prepare_paper_eval --bank $bank
& $py -m $module check --bank $bank
& $py -m $module list --bank $bank --out .\inventory
```

`--out` 必须是题库外的新目录。脚本保留已有文件，下载后校验固定版本。若上游重新打包导致摘要不符，换用已核验的原始压缩包。PersonaMem 读取固定的 800 个 backend JSON 和 official-code.zip。MiuLife 读取校验过的 source.zip，原始提交为 `0ff9685a`。GDPval 只取固定 parquet 和题目引用的 261 个输入文件，不下载参考交付物。原始表含评分规则和参考交付物路径，仅由评测进程持有。

`check` 和 `list` 不发起模型请求。前者列出本地依赖、题目覆盖和缺失的环境变量，后者额外给出可选 ID。检查退出码 0 表示本地就绪，缺少凭据请看 `missing_keys`。只使用同一个已授权官方账号时，两条命令都可加 `--shared-official-key` 检查共用配置。服务可达性、账号权限和真实判分须另测。检查会遍历大文件，预计需要数十秒。

只做回归时，可让测试在 HTTP 层用固定响应替代所有模型。临时环境变量仅在这个终端生效。

```powershell
$env:DARA_PAPER_TEST_BANK = $bank
$env:DARA_MIULIFE_TEST_ARCHIVE = Join-Path $bank 'official/miulife/source.zip'
& $py -m pytest -q -n0 -o addopts="" tests/environments/benchmarks/test_paper_eval.py tests/environments/benchmarks/test_r9_miulife_native.py
```

## 真实求解与评分

DeepSeek 处理 GDPval 和 MiuLife 时，在启动会话前关闭无关的对话和个人记忆检索，保留原生 `submit_result`。每轮由 Dara Worker 核验一条动作消息，再由工作台解析执行。SQL、文件和手机模拟器的操作仍按原规则检查。PersonaMem 保留原生对话工具，成功读取的回执会标明证据 ID。实际方式记录在 `result.json` 的 `solver_response`。比较历史结果时请标明工具访问的变化。

默认或显式传入 `--deepseek` 时，三个角色统一用 `DEEPSEEK_KEY` 和 DeepSeek 官方 Chat Completions 接口，推理强度 low，失败时不切换账号或模型。2026-12-23 核对的[官方接口](https://api-docs.deepseek.com/api/create-chat-completion/)使用 `deepseek-flash` 指向 V4.1-Flash-1214。结果中的 `requested_release` 记录目标，`model` 记录实际请求名。别名可更新，复现实验时重新核对映射。此配置保留 MiuLife 原生投票规则，但模拟用户和裁判的模型与原版不同。

Penguin 路线在 `check`、`list` 或 `run` 加 `--penguin`。它仅从环境变量 `CODEX_PENGUINE_KEY` 读取凭据。求解、模拟用户和裁判都通过 `https://penguinapi.org/v1/responses` 请求 `gpt-6.2-sol`、low，不回退官方接口。MiuLife 的原生用户、裁判和 PersonaMem 的独立裁判沿用原提示，适配消息格式。此选项不能与 `--shared-official-key` 或 `--judge-model` 一起使用。

```powershell
& $py -m $module check --bank $bank --penguin
# 以下命令产生费用，仅在有实测预算时运行
& $py -m $module run --live --penguin --bank $bank --suite miulife --case 3 --out .\miu-penguin-dev
```

只有 `run --live` 会请求模型。复核历史 OpenAI 路线时用 `--separate-official-keys` 选择分角色凭据。求解读取 `OPENAI_OFFICIAL_KEY`，GDPval 和 PersonaMem 的独立裁判读取 `DARA_EVAL_JUDGE_KEY`，MiuLife 读取 `DARA_EVAL_MIULIFE_USER_KEY` 和 `DARA_EVAL_MIULIFE_JUDGE_KEY`。若获准共用同一 OpenAI 账号，显式加 `--shared-official-key`。固定端点不接受自定义地址或桌面中继。

以下各行是单独的 DeepSeek 开发题示例，真实运行会产生费用。只有历史 OpenAI 配置允许对 GDPval 和 PersonaMem 用 `--judge-model` 更换裁判。

```powershell
& $py -m $module run --live --bank $bank --suite gdpval --case 83d10b06-26d1-4636-a32c-23f92c57f30b --out .\gdp-dev
& $py -m $module run --live --bank $bank --suite personamem-v3 --case '37/37:0009:485429' --out .\persona-dev
& $py -m $module run --live --bank $bank --suite miulife --case 3 --out .\miu-dev
```

同一套可重复提供 `--case`，串行运行。输出的 `plan.json` 记录选题与请求上限，`0001/result.json` 等记录逐题状态和分数。求解在 `solve/` 下。GDPval 和 PersonaMem 另存 `grade/`，MiuLife 原生判分位于 `solve/native-grade/`。这些目录含原始题面、模型回答或判据，勿回放给求解器。查看 `graded`、`pending`、`incomplete` 三种状态。未完成、缺判票或调用出错保留空分，批次返回非零。程序异常会中止后续题目。额度为请求数，不限制金额或 Token，也不保证能完成所有题。

| 套件 | 默认单题调用额度 | 可报告的结果和边界 |
| --- | --- | --- |
| [GDPval](https://huggingface.co/datasets/openai/gdpval) | 求解 12，裁判 7 | 本地文本评分。Dara 多轮读输入、写文档并提交，裁判读取交付物文本逐项判断。DeepSeek 裁判每批至多 20 个判项，单次输出上限 16,384 Token，记录在 `judge_max_tokens`。得分为命中项的带符号权重和除以全部正权重之和再乘 100，可为负。保留扣分条目，缺票不计分。没有做专家成对盲评。 |
| [PersonaMem-v3](https://github.com/bowen-upenn/PersonaMem-v3) | 求解 8，裁判 6 | 仅三类文本题。按时间截断用户对话和允许的公开活动，经 Dara 事实记忆回答，再用上游回放器判分。个性化答复看 pr_query_score_0_10，新建议看 alignment_score（0–3），个人事实问答看 abstention_quality_0_10。各项分别汇报。没有覆盖完整应用操作和推荐列表。 |
| [MiuLifeBench Lite](https://github.com/miulab-ai/miu-life-bench-lite) | 助手和模拟用户共享 30，另预留裁判 27 | 原生 Node 场景、用户投票、关闭状态及独立确认检查。输出原生 total 和 pass。裁判可用剩余总额度。一次模拟无法得到多次重复的 pass@3 或 pass^3。 |

`--solve-cap` 和 `--judge-cap` 调整请求次数。MiuLife 的第二个值是预留，二者合计不得超过 100。上游三套题目不能用同一个平均分比较。

MiuLife 原生对话判定每项投 3 票。开发样本中有一题需要 21 次裁判请求，原预留 15 次时未能出分。当前入口默认预留 27 次，单题总上限为 57 次。要复现旧上限，显式传入 `--solve-cap 30 --judge-cap 15`。

2026-12-24 起，GDPval 的 DeepSeek 裁判单次输出上限从 6,000 调整为 16,384。其余两套的角色调用仍为 6,000。若比较历史答卷，先按统一配置完整重判，不拼接不同输出上限的判票。遇到不完整的模型回复，可在 `grade/judge-failures.jsonl` 查看停止原因和已回报的 Token 数。

个性化答复另记 `pref_align_gated_percent`。按上游规则，将偏好一致性分数乘 10，触发泄露、过期偏好或无实质答复条件时记 0。缺判票和未交付仍留空。求解时提供授权范围和跨日重复的公开活动标签供检索，用户拒绝使用记忆时不追加提示。引用以成功读取操作的 ID 为准。只记录引用类型和未通过的检查项用于诊断。

MiuLife 的 `describe` 可一次查三个应用的工具签名。`read_many` 只接受至多四个独立的只读操作，按原生工具声明核对读写属性，再按顺序调用，逐次推进时间。写入仍需逐项执行，重复写入受保护。助手首次结束后若收到新通知，必须继续处理，只有原生环境已关闭的任务可正式送判。

## GDPval 工作簿

矩形数据表的表头非空且互不重复时，默认生成带筛选的 Excel 表并冻结首行。工作表示例 `{"result":1,"formats":{"B":"currency","C":"percent"},"totals":["B"]}` 按 Excel 列字母指定类型，在表格外写静态合计。ISO 日期和带百分号的数值会转为对应单元格类型。裁判另收工作簿回读证据及在容量内可完整放入的公开源表。只有无效判票批次会在剩余额度内重试，保留有效票。

有 XLSX 输入的题目自动启用整表接口。使用 Python 内置 SQLite 和现有 openpyxl，无需另装 Excel、启动数据库或改运行参数。每道题独立保存可见工作表和查询结果。原来的按页读文本和写基础 DOCX、XLSX、PPTX、PDF、纯文本的操作保留。无法保真还原版式、图表或重算公式。

| 动作 | 返回或效果 |
| --- | --- |
| `{"sheets":1}` | 第一个输入文件的可见表名、查询用表名、非空行数、最末列和可容纳的首行样本。 |
| `{"query":"SELECT ..."}` | 在本题表上执行一条只读 SQLite 查询。列名用 Excel 列字母，`_row` 是原始行号。含表头，跳过全空行，日期和公式按文本读入。返回结果编号、列名、结果总行数、至多 25 行预览和预览截断标记。 |
| `{"write":"output.xlsx","body":{"Data":{"result":1},"Notes":[["Note"]]}}` | 将第 1 次成功查询的**完整快照**连同列名写入 Data，Notes 使用给出的行数组。可以组合多个结果。查询中看似公式的字符串保持文本类型，避免把输入数据当作公式。 |
| `{"task":true}` 和 `{"done":true}` | 前者取回原题和输入清单，后者检查并提交已写文件。 |
| `{"write":"output.xlsx","body":{"Data":{"result":1}},"done":true}` | 在同一轮写入并明确提交。先验证新文件与已有文件的整包内容，通过后才替换同名草稿。此操作同样适用于其他支持的输出格式。 |

剩余调用数包含当前请求。最后 3 次会提醒交付和提交，空间允许时列出草稿名。仍允许查询和纠错。只有显式的 JSON 布尔值 `"done":true` 且校验通过才计为已提交。只写文件并耗尽预算时，`result.json` 记录 `call_limit_without_submission`，草稿摘要留在 `solve/run.json` 的 `drafts`，成绩为空，不调用裁判。

拒绝动作时，助手收到出错环节和简短说明。`worker_turns` 另存该次回复摘要和最多 4,096 字符的脱敏片段，仅供本地排查。回复片段可能含题目数据，请勿作为提示回放。只读查询允许对中间表做 `COUNT(*)`，系统表、未授权表和写操作仍受限。

查询最多返回 5 万行、25 万个数据单元格和 400 万字符，超限拒绝整次查询。单个工作簿最多写入 25 万个单元格，含表头。全部交付物序列化后至多 24 万字符，其中非 XLSX 部分仍限 6 万字符。提交前检查超限并允许在剩余额度内替换文件。判分按原规则向每批裁判发送完整交付内容，大文件会增加输入 Token，远端还受服务上下文限制。可在 `solve/run.json` 查看查询、预览与各表写入行数。工作簿接口属于 GDPval 评测环境，比较新旧实验时需注明该差异。
