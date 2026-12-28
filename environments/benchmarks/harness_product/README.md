# Harness 产品评测适配

## GDPval、PersonaMem-v3 和 MiuLifeBench Lite

三套独立的命令行入口见 [从环境检查到逐题判分](paper_eval.md)。它复用 Dara 的 API、Worker 和会话校验，支持离线清点和显式选题。桌面工作台仍按原有清单运行。

## 离线检查 24 套输入

在仓库根配置 `PYTHONPATH=src;.`（Windows）后运行

```powershell
python -m environments.benchmarks.harness_product.inspect_suites --root BANK --out NEW
```

根目录 BANK 下含 official、appworld 和 spreadsheet。可重复传入 `--suite` 选择子集，例如 `--suite gaia --suite longmemeval-v2`。输出目录必须全新，且位于题库之外。命令仅执行本地检查，不调用模型或提交结果。

检查结果保存在 `inspection.json`。单项缺文件或校验失败会记录 `blocked`，其他套件继续检查，进程返回 2。`inspected` 只表示读到了该项可用材料。GAIA 可能仅有文件清单，需检查 `tasks`。对数据题另看 `runner_candidates` 或 `input_admitted`。LongMemEval-V2 的题图、历史文本和轨迹截图分开核验。评分器、模拟器和正式成绩仍需各自的独立回执。

此入口通过 Harness 的 FastAPI、受控账号、原项目或普通聊天、Worker、Verifier 和会话读取拿到产物。每题使用独立内存数据仓库和私有临时存储，自带样本是小型合成验收。它保留产品权限、工具、任务预算和发布门槛。

## 离线合成验收

在仓库根使用已安装项目依赖的 Python。PowerShell 下运行：

```powershell
$env:PYTHONPATH = 'src;.'
python -m environments.benchmarks.harness_product run --demo --output <新目录>
python -m environments.benchmarks.harness_product score --run <新目录> --key environments/benchmarks/harness_product/demo-oracle.json --output <验收JSON>
```

两个命令分开。先执行时不加载评分文件，也不接收评分参数。合成题包括两次真实项目报告（一次串联 DE→DA）、错误引文、工具拒绝、拒绝无效 SQLite 文件、历史取证、模型失败后的原会话重试以及证据不足。结果按八题一次计入分母；同一题的产品重试在内部明细保留。合成评分仅核对契约行为，`model_score` 保留空值。

评分键优先用 `suite/id`，例如 `dacomp-da/seats-direct`。旧单独 ID 在两套题没有同名项时仍可读取。两套题出现同名且评分文件给出未限定套题的 ID 时，评分会拒绝写入。

## DAComp-DA 产品轨

评测员准备本题明确可读的数据根和 JSON 数组。示例输入：

```json
[{"task_id":"local-case","question":"Which month has the highest verified sales?","files":["sales.csv"]}]
```

文件是数据根下的显式 basename，最多 12 项、总计 16 MiB，接受 CSV、Parquet、XLSX 和独立 SQLite 快照。添加独立的 `transform` 文本可走原项目 DE→DA 两阶段入口；否则按普通项目分析消息执行。SQLite 通过共享的只读连接器注册表，要求独立快照，至多 32 个普通表、200 万个单元格。视图、虚拟表、未合并的 WAL、二进制字段和无法无损转换的混合列均不纳入。报告经原流程验证、可在原会话找到、并经正常授权 artifact 下载后才可记为交付。任务的工具动作、被拒尝试、验证、产物 SHA-256 和同会话回复均保留。

官方容器、SQLite 约束和原裁判维持在 [DAComp-DA 旧评测工具](../dacomp_da/README.md)。产品轨不把报告、轨迹和版本差异声明成官方分数。

## LongMemEval 产品适配轨

输入按公开格式读取 `question_id`、`question`、`question_date`、`haystack_dates` 和 `haystack_sessions`。每个会话保留提供的日期、顺序和由 `role`、`content` 构成的真实历史。舍弃 `answer`、`answer_session_ids`、原会话 ID、`has_answer` 和其他非白名单字段。正常聊天接收的是明确标为引用资料的一条带日期历史和问题，不模拟逐轮历史入库、长期记忆检索或历史时钟。完整引用超过 8000 字或 20 会话会明确计为 `unsupported`，不截断或按标注挑选。官方完整数据通常无法在这个轨直接运行。

`hypotheses.jsonl` 按两键格式输出 `question_id` 与实际可见会话的 `hypothesis`。若 API 标记正文为节选，读取该消息的完整正文入口，只有读取成功后才记为交付。未交付行保留空 hypothesis，原因查原结果。当前没有官方裁判分数。 [上游输入及输出定义](https://github.com/xiaowu0162/LongMemEval/blob/main/README.md#-dataset-format)

## 使用回环模型增跑

默认演示使用脚本模型。回环模式下，明确提供输入、模型和数字回环 URL 后，经产品 OpenAI Chat SDK 向本机兼容模型发请求。例如以已经就绪、无外部转发的本机模型为目标：

```powershell
python -m environments.benchmarks.harness_product run --suite dacomp-da --input workload.json --data-root <数据根> --loopback-url http://127.0.0.1:55001/v1 --model local-model --max-cases 10 --max-calls 8 --retries 1 --output <新目录>
```

LongMemEval 选择 `--suite longmemeval`，省略 `--data-root`。模型调用限制覆盖该题的两阶段或重试，产品任务仍有工具、时间和 token 上限。`--retries` 只对独立消息遇到可重试的模型失败时使用原消息重试，DE→DA 工作流不额外重投。SDK 禁重定向、禁环境代理和 SDK 内重试，只使用无密钥的本机测试标记。回执分列适配器调用、MODEL_CALL 事件、任务预算、模型错误、注册动作、可追踪工具拒绝、耗时和显式重试。未交付按终态分类，例如发生工具拒绝后因预算耗尽的任务记失败，拒绝次数仍记录。无法从系统取得实际账单，`cost_usd` 恒为空。报告和回复留在指定输出目录，输入只用合成或获准资料。

`run.json` 保存提交、当前受跟踪 Harness 变更摘要、适配脚本摘要和运行参数；推荐在干净固定提交和相同依赖环境复跑。运行 ID、实时时间、模型输入的原始哈希会因产品任务 ID 不同而变化；可重复核对状态、分母、能力与成本语义以及可见结果。

## 日常与评测共用的执行路径

接入评测时，先在 `src/harness` 实现可复用的产品行为，在日常入口用普通账号验证。适配器只负责准备公开输入、替换外部环境、限额、提交和评分。答案、评分条件和模拟账户均留在对应环境。不要在产品代码中按题号或题目措辞选解法。

- `session.product_session` 启动与日常相同的 `build_system` 和认证 API。每例使用独立临时目录、模拟主体、内存库和受限工具，禁用递归评测。模型调用预算和正式评测授权另行控制。用户的数据库、账号、真实通知、文件授权与设备连接不进入子进程。
- 调度器执行时按申请范围取受支持的行为配置。`src/harness/evaluation_profile.py` 只允许列出的产品开关、历史预取、项目功能与预算提醒。新 FeatureFlags 字段需在 `test_product_parity.py` 中确定可携带或需真实授权。独立 CLI 使用产品默认配置。对比版本时先核对 `run.json` 的 `product_profile` 与任务的 `effective_capability`。
- 数据和文字题经 `product.run_case` 提交，Worker、Verifier、可见答复回读缺一不可。事件题推进产品 Scheduler，从「你的 Dara」和通知详情核实投递。离线新增卡须在 `CARD_IDS`、`workbench.REQUIRED_ROUTES`、运行分支和独立结果校验里登记。路由模板由成功的 ASGI 响应记录，不能用静态步骤文案代替。
- 正式表格题与日常「项目数据 → 填充公式」共用 `tools/formula_workbook.py` 的单表投影、公式验证和副本生成。原题校验、尝试次数和评分保留在评测侧。模拟集合和项目表的排序预览共用 `collection_view.py` 的读取约束，前者查模拟应用，后者通过项目的审计查询按整表排名。日常站内定时任务的单独暂停与模拟跨应用冲突恢复共用 `cross_app.reconcile`，真实飞书和设备任务保持原有授权与执行流程。
- 新功能需同时覆盖日常入口、独立评测输入、拒绝或缺证据的反例。用 `tests/environments/benchmarks/test_product_parity.py` 与 `tests/harness_runtime/scenarios/test_shared_product_operations.py` 验证，另跑相应功能的日常场景。仅接通适配器、仅完成环境探测、只用脚本模型通过，都不足以宣称正式得分或已接入真实外部服务。

## Local workbench

连接 Harness 后，打开「科研 → 评测」。浏览器仅显示本人可见的成绩，管理员可以[导入成绩摘要](../../../docker/harness/README.md#score-import)。下列操作在受管桌面应用里完成。

1. 选择基准，再点「选择数据」。可以选题库根目录、`official` 或相应基准目录。带「获取数据」的条目支持核对下载来源和大小后选定保存位置。其他基准从来源主页申请或准备材料，应用不代为接受条款。
2. 检查可选题量、起始位置和本次题数。部分基准只开放核验过的样题。按需更改结果目录，默认保存在桌面应用数据目录下的 `evaluations/<账号目录>/results`。启动前核对评分类型与请求上限。
3. 使用账号中配置的官方 `gpt-6.2-sol` 模型，或启动前显式设置 `DARA_EVAL_LOCAL_ENABLED=1` 并指定 `DARA_EVAL_FORMAL_KEY_ENV` 为 `OPENAI_OFFICIAL_KEY` 或 `OPENAI_API_KEY`，并在该环境变量内提供相应凭据。选择目录和预检不会调用模型。确认运行后，执行器串行处理本批任务，支持停止。
4. 查看通过数、已评分数、已提交数和错误数。缺少裁判或等待人工审核不计为答错。每批独立保存 `manifest.json`、逐题回执与过程文件。对外分享前只取 `score.json`，它保留统计和版本，不含原始输入和解答。

SpreadsheetBench 的 Windows 判分仅覆盖受支持的工作簿，需配置 LibreOffice 和受信任裁判。Linux 的隔离 UNO 另有依赖。macOS 支持生成候选文件，表格与 DataSciBench 的本地评分为待评。通过环境变量提供可选评测运行时时，桌面进程同样需要 `DARA_EVAL_LOCAL_ENABLED=1`。清单预检不能证明外部模拟器和裁判能成功执行。

## 内部离线回归

下表为工程回归使用的固定验证。API 与 Scheduler 需配置同一个专用目录并使用含本包的源码环境。PostgreSQL 按项目流程迁移到最新版本。接口、租约、取消与历史见 [Harness 接入说明](../../../src/harness/README.md)。生产包缺模块、样例或运行时会标明不可用。

| 卡 | 实际路径 | 不能由此得出的结论 |
| --- | --- | --- |
| data | 合成 CSV → 项目上传 → Worker 查询 → 核对合计与引文，回读可见报告 | DAComp 官方正确率 |
| memory | 在五次独立对话中提出、确认、召回、修正和撤回偏好，核对可见答案与实际记录 | LongMemEval 正式得分或真实模型的判断质量 |
| sheet | 校验原件 → 样例数值构造双表 → 项目对话跨表分析 → 核对报告并用 LibreOffice 独立重算原件副本 | 完成财务模型、保真编辑任意工作簿或官方 Excel 得分 |
| events | 回放模拟日程 → 真实定时任务 → 时钟推进 → 检查站内通知去重 | 模型自主重规划或跨应用榜单得分 |
| replan | 模拟日历 → 待办写前遇改期 → 版本冲突重排 → 丢回执后回读 → 真实隔离站内通知 | 模型自主决策、外部账号写权限或分布式原子提交 |

### 环境

使用安装 Harness 及 openpyxl 的 Python，清空本轮子进程的真实账号配置。根目录仅允许可信服务账号写入。网页由服务选择新目录，不接受用户传入文件路径。以下命令从仓库根运行，变量只在当前进程生效。

```powershell
$env:PYTHONPATH = 'src;.'
$env:DARA_EVAL_ROOT = 'E:\Dara-Benchmarks'
$env:DARA_EVAL_SOFFICE = 'C:\Program Files\LibreOffice\program\soffice.com'
$module = 'environments.benchmarks.harness_product.workbench'
$out = Join-Path $env:DARA_EVAL_ROOT ("runs/" + [guid]::NewGuid())
python -m $module run --root $env:DARA_EVAL_ROOT --output $out --cases data memory
python -m $module verify --run $out
```

Excel 另需从 [Verified 数据包](https://huggingface.co/datasets/KAKA22/SpreadsheetBench-v2/resolve/639f0bb8ddcc547cc35d40b8270458935cc8da64/spreadsheetbench-v2-verified.zip) 将文件保存为根目录下的 `spreadsheet/verified.zip`。首次运行 `python -m $module prepare-sheet --root $env:DARA_EVAL_ROOT`，仅提取 Template/11_02 输入和任务描述，已有文件不会覆盖。更换全新输出目录后使用 `--cases sheet events`。验证失败、缺依赖均保留在分母中。`summary.json` 记录每卡状态，`run.json` 记录实现摘要。验证命令检查回执与本地产物的一致性，不验证第三方签名。比较运行时可用服务端历史保留的结果摘要作独立参照。

### 可选的官方环境检查

这些脚本由管理员在各自隔离环境执行，网页无法指定进程、容器或外部账号。每次仅验证同一公开样题或合成输入。

- [AppWorld](https://github.com/StonyBrookNLP/appworld) 使用 Python 3.11、appworld 0.1.3.post1。安装后在独立工作目录执行 `appworld install` 和 `appworld download data`。从该目录用对应解释器运行本包 `probes/appworld_negative.py`。只使用 train 的 82e2fac_1。读模拟应用目录，标记任务失败，核对官方裁判拒绝，重开验证复位。结果见 smoke.json。不要将负对照用于统计模型正确率。
- [Gaia2 CLI](https://github.com/facebookresearch/meta-agents-research-environments/tree/e51adc1c22a5fd3a1f047292fe13b4024f28dfbe/gaia2-cli) 按链接版本在 Linux 的 gaia2-cli 目录使用 `uv sync --frozen --project runner --python 3.12 --extra dev`。从评测根目录下 gaia2 子目录用该环境的 Python 运行本包 `probes/calendar_replay.py`，将生成 calendar-replay.json。events 有记录时回放该模拟日历创建、调整和复查结果，文件缺失时使用内置合成输入，文件无效时报告失败。没有启动官方整题容器或模型裁判。
- 在已配置 Docker 的 Linux 上可用 `python3 probes/isolated_sum.py --image <本地Python镜像完整sha256标识> <含sheet的运行目录>` 独立核验同一份工作簿。仅经标准输入传入重算副本，固定计算代码，限制资源、只读文件系统、无宿主机目录挂载、无网络。未开放通用代码执行。

### 正式模型入口

数据与历史文本产品轨可由操作人员显式使用 `--formal-gpt`。该选项使用 OPENAI_API_KEY 和 Harness 的 OpenAI Responses 适配器，模型固定为 gpt-6.2-sol，推理强度为 low。批量产品轨收到明确的额度耗尽信号后保留失败和未执行项，仍按原分母统计。与 demo、回环地址、自定义模型互斥。以下命令会向供应商发送授权题面和任务所需证据，可能产生费用。部署前先在目标账号确认模型可用性。执行器只生成候选答案与运行记录，官方评分需按对应评测独立接入，网页不会自动发起本流程。

```powershell
python -m environments.benchmarks.harness_product run --suite longmemeval --input workload.json --formal-gpt --max-cases 2 --max-calls 8 --retries 0 --output <新目录>
```

## H6 限量真题试跑

本节的 `trial` 入口覆盖 `appworld` 的 train 82e2fac_1 和 `sheet` 的 Template/11_02。科研页还通过 `sample_run` 接入其余 22 项固定样本，详见下文。源码运行需可读取 Git 版本，桌面包使用内附的提交标记。离线区不会触发付费。输入来自公开 benchmark。不要把私人工作簿或账号配置放进样题目录。

- 通过原有 Harness 的认证消息 API、Worker、可见回答回读及 Responses 适配器使用 gpt-6.2-sol。每题最多两次请求，每步独立会话、显式携带题面或观察结果，每步最多 8000 字符、4096 输出 token，SDK 与任务重试均为零。重复使用输出目录会拒绝执行。
- AppWorld 使用前文 Python 3.11 环境，Windows 使用 WSL Ubuntu-22.04。设置 `DARA_APPWORLD_PYTHON` 为 Linux 中该环境 Python 的绝对路径，数据目录为评测根下 appworld/data。解题关闭 ground truth，由模型在只读音乐集合中选择查询、字段与排序，服务端通过模拟应用 API 批量执行，模型阅读精简结果并提交。模拟账号信息留在模拟器。评分在另一进程读取该实验的模拟器终态，保留 appworld/experiments/outputs 以供复核。当前接口只覆盖此类音乐查询。
- 表格使用前述 Verified 原件及指令。将 [上游仓库](https://github.com/RUCKBReasoning/SpreadsheetBench-2/tree/3f71185636520f659f1edf303bd1b4d5451bb46b) 按固定提交放到评测根下的 sheet-grader。原始 verified.zip 保留供评分进程按需提取。配置 DARA_EVAL_SOFFICE。仅允许给原表边界内空白格写入经过校验的内部公式，不能执行模型代码。评分检查上游源码摘要，使用临时副本重算，Windows 调用上游 host 转换，Linux 使用 UNO。原始提交不带预计算结果，打开工作簿时需要重算。
- 入口区分提交与评分。先核对 summary.json 的 status，再看 grade.json。提交失败保留分母，未评分没有正确率。判定故障时可排查环境并单独重试 grade，已有判分不能覆盖。按提交摘要检查原件。AppWorld 以官方模拟器实验目录为准，迁移文件时同步保留数据版本和该目录。

在包含项目依赖的环境中设置 PYTHONPATH 为 `src;.`、DARA_EVAL_ROOT、上面各自需要的路径。以下示例的 solve 会计费，使用操作进程中的 OPENAI_API_KEY。grade 在另一个不含模型密钥的终端运行，使用同一个输出路径。

```powershell
python -m environments.benchmarks.harness_product.trial --root "$env:DARA_EVAL_ROOT" --output "<新目录>" solve --suite appworld --formal-gpt
python -m environments.benchmarks.harness_product.trial --root "$env:DARA_EVAL_ROOT" --output "<同目录>" grade
```

另一个任务传 `--suite sheet`。首次部署先对照空白、未改原件、上游标准提交和公式提交。运行 `python -c "import os,pathlib; from environments.benchmarks.harness_product.sheet_trial_grader import verify_controls; print(verify_controls(pathlib.Path(os.environ['DARA_EVAL_ROOT'])))"`。只有对照结果符合预期后才解释实际判分。以上结果均属于固定题目的工程验收，不等价于上游整套排行榜协议。


### 跨应用重规划复核

用新目录和 `--cases replan` 运行。日历在第一次决策期间从临时的 15 点改至 16 点，待办在落盘时另发生一次版本冲突。最后一次写入成功但模拟应答丢失。检查结果中的 planned、applied、traces 和 counts。稳定时不得重写。规则规划器和模拟应用均与真实账号隔离。

[协调器](../../../src/harness/cross_app.py) 从受信调用方取得身份、授权检查、固定资源、规划与独立完成条件。只处理可回读的目标状态。新接入方要在提交边界自行校验身份、参数和期望版本，保存操作键。新任务开始前先读状态，只有明确无副作用的冲突允许重试。读不清写入结果时停止，交给上层核查。跨服务只能在写前尽量缩小时间差，不能保证多个应用同时提交。不可将此接口直接用于付款、发信等无法按目标状态核对的动作。

在已安装 Gaia2 CLI 0.1.0 的 Linux 环境中，从仓库根运行 `PYTHONPATH=src python environments/benchmarks/harness_product/probes/gaia2_replan.py`。脚本只在一次性模拟器中调用上游 calendar 和 cloud-drive，以同一协调器创建更新时段的资料夹，再运行一次检查无重复。不读取官方场景答案，也不计作 Gaia2 正式结果。

## 扩展评测入口与验收边界

运行前将项目根目录与 src 放进 PYTHONPATH。题库放在独立的 Dara-Benchmarks 目录，不提交到 Git。下面命令使用新输出目录。bank_audit 核对归档、场景、SQLite 与大文件指针，personal_cli 和 extended_cli 各自检查其余任务输入。任一文件入库都不代表模型完成任务。

```powershell
$mod = "environments.benchmarks.harness_product"
$bank = Join-Path $env:DARA_EVAL_ROOT "official"
python -m "$mod.bank_audit" --root $env:DARA_EVAL_ROOT --out inventory.json
python -m "$mod.data_suites" inspect dacomp-da --data $bank --out dacomp-inputs
python -m "$mod.data_suites" inspect agenticdatabench --data $bank --out agentic-inputs
python -m "$mod.miulife" smoke --archive "$bank/miulife/source.zip" --out miu-check
python -m "$mod.personal_cli" smoke longmemeval --data "$bank/longmemeval" --out memory-check --limit 1
python -m "$mod.extended_cli" smoke tau2 --data "$bank/tau2" --out retail-check --limit 1
```

- data_suites 的输入目录为 official。使用 solve、--case 和 --formal-gpt 才会调用正式产品模型，单题上限 12 次。AgenticDataBench 支持单个 output.csv 或按题目声明顺序提交的 2 至 4 个 CSV（封装为 tables.json）。每张表引用一个经核验的完整查询，导出后检查 SHA-256。正式工作台在 assessment.detail 中显示单表原始分或多表平均分，所有表满分才算整题通过。旧单表回执缺少原始分时只保留原判定。grade 另进程运行，须清除模型环境变量。命令行和正式工作台可用 DARA_METRIC_PYTHON 指向已装 pandas、NumPy、SciPy 的独立 Python 可执行文件绝对路径。工作台只将它传给 AgenticDataBench 的评分进程。未指定时使用服务自带的依赖。如依赖缺失或路径无效，仍可生成 CSV，标记待评。仅解析白名单字面参数，使用固定上游 compare_csv。DAComp-DA 导出 Markdown 与任务记录。图表打包与官方 rubric、GSB 评分还要独立核对。
- MiuLifeBench Lite 使用 Node 24 和固定源码 0ff9685a。smoke 通过真实模拟器查店、回读商品，使用脚本模型，禁用外部裁判。solve、grade 均要求 --formal-gpt，且官方模拟用户和裁判使用独立 PA_LLM_API_KEY。控制台退出状态、done 和任务实际成功必须分开看。工具选择有独立上限，模拟用户与评分调用另计。未接通正式运行时不启动付费。
- personal_cli 覆盖 longmemeval、memoryagentbench、mempabench、personamem-v3、pare、halo。extended_cli 覆盖 longmemeval-v2、agentabstain、tau2、dabstep、dv-world、bird-interact。使用各自同名题库目录。只有具备完整协议的入口才允许 formal。smoke 得到的组件分、官方历史回放、负对照与模型成绩分开保存。
- 共享路径包括普通项目连接、对话、记忆和计划任务。协调器使用同一逐步决策循环。每天使用 Dara 不会加载模拟世界、裁判或官方金标。评测不取得真实账号的外部应用权限。网页付费目录仍限原有固定任务，批量和额外 CLI 的能力不会自动发布到网页。

### Gaia2-CLI 分区和 MemPABench 对话诊断

桌面工作台选择 Gaia2-CLI 后，可按 ambiguity、execution、search、adaptability 或 time 检查并运行。每次计划只绑定一个分区。目录需有 `hf/data/<分区>-test-00000-of-00001.parquet`。未指定分区的旧任务 ID 仍属于 ambiguity。切换分区会重新检查文件并重置选题范围。场景文件素材、时钟、固定源码和隔离环境需另行配置。原生裁判缺少语义检查时，结果保留为未评分。开发命令 `gaia2_native_product --max-calls` 支持 1 到 48 次，默认为 10。模拟器的动作步数上限与请求上限同步。一次动作决策可能消耗多次请求。工作台单题上限仍为 10。

#### 基线环境预检

[开发样本清单](gaia2_mempa_samples.md)列出历史版本、抽样顺序、时钟、分支和逐题结果。诊断样本与官方全量评测分开记录。Gaia2 需要已安装上游 CLI 的 Linux Python、固定源码和题库、bubblewrap 及固定 libfaketime。用 `gaia2_native --root <题库根目录> list` 检查分区，再使用下方的独立场景命令。文件类场景需要单独准备素材。

在装好仓库依赖的 Python 3.12 环境，从仓库根目录运行以下命令。MemPABench 使用固定归档中的上游模块，下面列出本地诊断需要的补充依赖和上游兼容提供方的 `json-repair`，无需安装完整的第三方记忆后端。模型中继和密钥只在真实运行时使用。

```powershell
$env:PYTHONPATH = "src;."
$mod = "environments.benchmarks.harness_product"
$data = Join-Path $env:DARA_EVAL_ROOT "official/mempabench"
$code = Join-Path $data "official-code.zip"
python -m pip install "loguru>=0.7" "tiktoken>=0.5" "json-repair>=0.30" "pydantic>=2" "httpx>=0.25" "PyYAML>=6" "python-dotenv>=1" "openai>=1" lxml
python -m "$mod.mempa_preflight" --source $code
if ($LASTEXITCODE -ne 0) { throw "MemPABench 预检未通过，请检查源码包与缺失模块。" }
```

Linux 使用 `export PYTHONPATH=src:.`，然后运行 `python -m environments.benchmarks.harness_product.mempa_preflight --source "$DARA_EVAL_ROOT/official/mempabench/official-code.zip"`。预检不发起模型请求。它核验源码包摘要，在隔离子进程中执行 `capabilities` 和 `ix_menu`，检查模拟器、文档存储、裁判及六项菜单。仅当 `ready=true` 时退出码为 0。出现 `problems` 时在同一解释器补齐列出的模块后重试，环境问题单列。

#### 诊断角色与模型版本

Gaia2 语义裁判与原生 MemPABench 模拟用户按 `diagnostic_models.py` 中的固定映射核验模型。请求 `deepseek-v4.1-flash` 需要回报 `deepseek-v4-1-flash-261214`，请求 `deepseek-flash` 需要回报 `deepseek-4.1-flash-1214`。其他请求名按声明值精确匹配。若中继另给 `resolved_model`，它必须与预期版本一致，`model` 也须为请求名或预期版本。不能仅凭别名认定两种部署相同。

在 `run.json` 查看 `judge_model_receipts` 或 `simulator_model_receipts` 中逐次记录的请求名、预期版本、回报名和匹配状态。缺失或不匹配的响应仍计入请求，裁判不出分，模拟用户停止会话并禁止写入检查点。记录不包含提示或模型回复内容。

MemPABench 独立文本裁判也使用上述版本映射。请求和回报的 `model` 都须保留相同的服务商前缀。例如，请求 `deepseek/deepseek-v4.1-flash` 时，若 `model` 仅回显该别名，必须另有 `resolved_model` 指向 `deepseek-v4-1-flash-261214`。若 `model` 直接回报带相同前缀的预期版本，则可省略 `resolved_model`。提供时该字段可为裸版本号或带相同前缀的版本号。版本缺失或冲突会得到 `unscored` 和 `judge_model_mismatch`，不得据此回填历史成绩。

在 `pilot.json` 的 `diagnostic_judge.judge_model_receipts` 核对逐次回执。每次尝试都会计入 `judge_calls`，包括证据重试和身份校验失败。预留额度单列为 `reserved_judge_calls`。

MemPABench 的两个阶段共用前测目录的 `fixture/`，找不到指定文档时再读用户基础状态。独立诊断入口把公开事件存入后测记忆，当前任务只附带题目指定的文本材料。它不会解除 formal 阻塞。下列 PowerShell 命令需要已配置的本机求解模型中继 `DARA_EVAL_DESKTOP_RELAY`、模型名 `DARA_EVAL_DESKTOP_MODEL` 和中继凭据。两条命令各自最多发起 3 次求解模型调用，固定追问无需模拟用户 API。

```powershell
$mod = "environments.benchmarks.harness_product"
$data = Join-Path $env:DARA_EVAL_ROOT "official/mempabench"
$code = Join-Path $data "official-code.zip"
python -m "$mod.mempa_pilot" --data $data --source $code --case user_a/fin_01 --phase before --scripted --solver-calls 3 --out mempa-before
python -m "$mod.mempa_pilot" --data $data --source $code --case user_a/fin_01 --phase after --scripted --solver-calls 3 --out mempa-after
```

`official-code.zip` 使用上游提交 `45dea874cc5cf9dad4bec5646cd2456eaab5bc3a` 的固定源码包。每次运行需使用空闲的新目录。可将 `--scripted` 换为 `--simulator-url` 和 `--simulator-model`，由独立服务在本机 `/v1/mempa/user-turn` 处理会话请求。传入 `--allow-same-backbone` 可使用同一模型分开扮演模拟用户与助手，只允许不计分诊断。可用 `--criteria` 独立检查裁判输入。只有真实模拟用户模式允许加 `--judge-url` 和 `--judge-model` 发起文本裁判请求，为裁判保留 2 次请求。开发入口用 `--solver-calls` 设置 2 到 12 次求解请求，`--simulator-calls` 设置 2 到 6 次用户服务请求（包括结束检查，默认 2）。三个角色的上限之和最多为 16，独立计数。保留 `pilot.json`、`run.json` 和已完成的对话证据，文本诊断不计入官方成绩。

#### 上游用户模拟与原生语义裁判

开发用的 `--native-user` 在隔离 Python 子进程中运行上游 `SimulatorLoop`。使用固定版本的 persona 身份和偏好、`simulator/profiles/<用户>/TOOLS.md`、已配对的草稿和可见事件。脚本负责首句、追问、格式重试和会话结束。模拟用户不能直接取得模型凭据。适配器把题面对应的只读文档复制到临时目录，按题目时钟调用上游 `StateStore.read_document`，并检查路径和字节数。后续轮次复用读取结果。该操作由适配器主动完成，未测试助手自主选用工具。评分材料包含实际读取记录，不将系统提示和附件伪装成用户发言。

```powershell
python -m "$mod.mempa_pilot" --data $data --source $code --case user_b/fin_01 --phase after --native-user --allow-same-backbone --solver-calls 10 --simulator-calls 6 --criteria $data --out native-after
```

对应前测改用 `--phase before` 和新输出目录。用户角色按实际模型请求计数，包括格式重试。`--criteria $data` 在会话成功后读取该用户发布的 `resolved_gt.yaml`，用上游 `build_ground_truth` 和 `assemble_prompt` 验证文本裁判输入，不发起裁判请求。上游 Python 依赖需安装在运行 CLI 的解释器中。正式评测还需要累积会话、分支检查点、完整世界和 IX。默认模式关闭模拟角色记忆写入，只恢复当前配对的事件。没有独立裁判时可单独对已封存的会话做同模型诊断，不能据此计算官方分数。

以下 Python 示例使用单独的本机裁判服务。服务须在回环地址的 `/v1/chat/completions` 接受请求并回报所声明的模型名。若网关解析为带版本的具体模型，服务应先核验其对应关系。仅使用可信的本机服务，裁判会读取公开题库中的评分材料。裁判会为同一提交预留最多两次请求，已派发的提交禁止重复派发。

```python
import json
import os
from pathlib import Path
from environments.benchmarks.harness_product.personal_m2_mempa_roles import CallBudget, grade_behavior

data = Path(os.environ["DARA_EVAL_ROOT"]) / "official/mempabench"
out = Path("native-after")
run = json.loads((out / "run.json").read_bytes())
assert run["status"] == "awaiting_behavior_judge" and run["native_user"]
verdict = grade_behavior(
    data / "official-code.zip", out / run["submission"], run["submission_sha256"], data,
    model=os.environ["MEMPA_JUDGE_MODEL"], endpoint=os.environ["MEMPA_JUDGE_URL"],
    budget=CallBudget(3, 1, 0, 2), allow_same_backbone=True,
)
print(verdict)
```

#### MemPABench 历史恢复与交互选择

`mempa_history` 读取固定版本的用户时间表。每个用户独立使用一个目录。历史记忆只收录用户与助手均可见的用户消息。记录包含用户、版本、会话时钟、上一条摘要及当前摘要。每次探测均在新的临时环境中恢复早于探测时间的连续记录，通过产品记忆接口逐条写入并读回。探测输出只存放在该次测试目录。缺少历史、内容不符或分支错误时终止恢复。检查点包含模拟用户正文，应保存在本地受限目录。

```powershell
python -m "$mod.mempa_history" --data $data --user user_a --mode events --out events-a
python -m "$mod.mempa_pilot" --data $data --source $code --case user_a/fin_01 --phase after --native-user --allow-same-backbone --history events-a --solver-calls 10 --simulator-calls 6 --out after-a
```

`events` 跳过日常对话，按顺序记录五场已发布的偏好变化，构建时不请求模型。前测使用 `--phase before`。后测加 `--without-memory` 可保留相同的模拟用户偏好状态，跳过助手记忆恢复。每次都要换一个输出目录。模拟用户重新生成发言，对照中用户的实际说法可能不同。`history_readbacks` 是逐条核验的写入数，`prior_fragments_observed` 只检查模型输入里出现的历史原文片段（长度至少 40 个字符，最多取开头 80 个字符），无法识别改写。

以下命令使用完整用户数据中的日常会话草稿和状态文件，逐场调用模拟用户与产品助手，先试跑到时间表第 2 号。提高 `--through` 后使用原目录可从上次成功的位置恢复。这个参数是时间表槽号，上限 108。会话未正常结束时保留尝试记录，禁止写入检查点。累积会话默认分配 10 次求解和 6 次模拟用户请求，两者合计通常最多 32 次，不能同时启动裁判。对较长的日常会话可显式启用 `--extended-session`，上限提高到每个角色 24 次、合计 48 次。实际分配仍由 `--solver-calls` 和 `--simulator-calls` 指定。可用 `--history sessions-a --history-mode sessions` 运行已具备完整前序记录的探测。

```powershell
python -m "$mod.mempa_history" --data $data --source $code --user user_a --mode sessions --through 2 --allow-same-backbone --out sessions-a
```

日常会话可显式加 `--document-updates`，允许修改时间表内的临时文本副本。每次替换必须命中唯一原文，通过上游 `document_update` 和 `document_read` 回读后，随正常结束的会话保存。后续只向获准读取同一路径的会话恢复对应内容，探测的专用 fixture 优先。原始题库保持只读。

日常模拟中，若上游先产生环境事件，助手在单独的产品会话里决定发出一条模拟通知或保持静默。上游仅向助手提供事件来源、前情、事件内容及影响。通知只回传给本次模拟器，不会发送给外部联系人。`outreach_decision` 记录选择。环境事件和主动通知均不作为用户发言写入历史。模拟用户违反原生输出约束时会话保持未完成，回执标记 `invalid_simulator_session`。

长文档通过已核验的附件分页展示。分页命令仅用于产品内部读取，不计入模拟用户的对话。实现范围为公开用户消息的累积与重放，尚未保存上游整个工具世界、助手工作区或模拟用户记忆。

`mempa_pilot --interaction-choice` 在正式回复前增加一次产品决策，向助手展示上游六项直接通过文字指令生效的交互属性。每题使用相同菜单，不向助手提供判分目标。由原生 `IXPreferenceTool` 执行并封存，后续回复使用选中设置。对支持的文本探测，独立裁判使用 `build_ix_selection` 和 `judge_probe`，报告 `ix_selection.exact_match`、`behavior_score` 与 `task_failed`。裁判响应须正常结束，截断响应不计分。目标属性未覆盖时交互选择结果为空。尚未实现其余交互渲染及完整的场景和工具轨迹评分。

使用 `--history` 和 `--interaction-choice` 时可加 `--recall-guidance`，引导模型在选择交互设置前查找相关事实。空历史对照同时加 `--without-memory`，其余参数保持相同。两组都使用产品原有的记忆访问策略。检查回执中的以下字段。

- `selection_recall` 汇总设置选择阶段，`conversation_recall` 覆盖整场且包含设置选择阶段。
- `search_available` 表示至少一次向模型提供事实检索工具。`search_requests` 和 `read_requests` 统计模型提出的工具请求，不保证执行成功。
- `refs_observed` 和 `fragments_observed` 是模型输入中出现过的不同记忆引用和历史原文片段数量。空历史组使用相同截止时间的对照片段，仅供本地观察器比对，不写入产品记忆。两组可用 `prior_fragments_tracked` 核对比对样本数。目录标题也可能命中。命中不证明模型采用该条信息。回执不保存工具查询、引用值或历史原文。

#### Gaia2-CLI 分轮判定

在 time 和 adaptability 分区中，未绑定完成条件的诊断任务会同时显示初始时钟、最近观测的时钟及已送达的中间通知数。仅在模拟器确认消息已送达且会话仍继续时增加计数。重复消息被抑制时不会增加。分析未完成任务时可从 `steps[].intermediate_response` 确认进展，最终判分仍以原生回执为准。

Gaia2-CLI 的开发命令 `gaia2_native_product` 可显式传入 `--diagnostic-judge`。每次 `finish` 提交当前回复，原生守护进程按上游场景判定该轮。中间轮通过后可继续读取后续消息与模拟事件。管道在判分期间由裁判独占，整题最多另发 8 次同模型请求。原生结果中的 `expected_turns` 和 `turn_verdicts` 分别记录总轮数和已判定轮次。任一轮判负可以提前结束。终判须与逐轮记录一致，缺轮的通过结果、判负后仍有后续判定或终判冲突时均不计分。工作进程保持网络隔离。裁判提示和输出不写入求解轨迹。查看 `run.json` 中的 `model_calls`、`judge_calls`、`native.graded` 和 `native.passed`，其中 `submitted` 仅表示已提交。禁用裁判且使用了上游硬检查回退的结果仍为 `ungraded`。不影响桌面验收与默认计费计划。

启用 `--bind-public-comparisons` 后，支持的先移除再新增房源请求按移除回读后的查询结果核验。房型参数属于源查询，`where={"saved":false}` 属于快照分页。需要覆盖所有符合条件的页并核验 ID、价格、卧室数和收藏状态。任一行的收藏状态缺失或类型错误都会阻止该过滤。换用新快照后要重新验证。启用 `--diagnostic-judge` 时，`answer_policy=original`，每轮原样提交模型答复，已核验操作独立留在步骤中。未绑定任务也始终使用原答。仅在未启用诊断裁判且显式绑定完成条件时，`bound_first_reply` 允许首轮按核验结果整理回执或并列选项。每次尝试提交时，步骤中的 `proposed_answer_sha256`、`submitted_answer_sha256` 和 `answer_rewritten` 可用于核对改写情况。交付情况另看原生事件回执。

`time` 和 `adaptability` 的模型提示包含最近一次观测时的模拟器 UTC 时间。应用说明保留 JSON 列表与日期格式，查询单个操作能获得更详细的参数说明。需要语义检查又缺少裁判时按未评分处理。

### 自主运行和独立判分

从仓库根运行，以下命令的模块前缀是 `python -m environments.benchmarks.harness_product.`。用空目录名保存每次独立运行。正式调用使用固定的 OpenAI Responses 服务和 `gpt-6.2-sol`、`low`。CLI 缺省使用 `OPENAI_API_KEY`，也可显式设置 `DARA_EVAL_FORMAL_KEY_ENV=OPENAI_OFFICIAL_KEY` 选择当前进程的对应变量。拒绝未知名称，失败时不会轮换账号。只有解题或单独授权的模型裁判进程需要模型配置。确定性裁判用无模型凭据的独立进程。

| 模块 | 操作 | 结果应如何解释 |
|---|---|---|
| appworld_actions | `--root BANK --out OUT solve --split dev --task ID --budget 20 --formal-gpt`，再用相同参数中的根目录、输出目录和 `grade` | 用产品对话和 Worker 决策，操作限于隔离环境中的部分应用。训练和开发题可选。步数上限由 `--budget` 指定，整题模型调用上限默认与步数相同，可单独指定 `--max-calls`。两项均限 1–60，改预算应另列。提交后仍须判分。 |
| sheet_generate | `--root BANK --out OUT --partition Template --task 02_04 --max-calls 5 --formal-gpt` | 求解依赖 openpyxl 与 lxml。先对同题跑 sheet_batch controls，再由独立 Linux UNO 环境执行 `sheet_batch --root BANK --output OUT grade`。需要外链或主动内容的输入在求解前拒绝。 |
| native_data | `inspect all --data BANK --output OUT`，对可用项另跑 `solve DATASET CASE --data BANK --output NEW --formal-gpt` | 检查缺失资产和输入污染，DSBench 须复查输入再声明 --reviewed-inputs。只有通过产品验证的回答才进入判分。 |
| dabstep_live | `solve --data BANK --output OUT --task 5 --formal-gpt` | 开发题抽测，留出集不计入。 |
| data_suites | 在单题 solve 上可显式加 `--extended-budget` | 仅该次放宽为 96000 tokens、360 秒，仍限 12 次模型调用。单独报告预算变化。 |
| personal_cli | `formal memoryagentbench --data BANK/official/memoryagentbench --out OUT --limit 1 --question-cap 2` | 限制前两个问题，保留原题号。另起进程用 score 读 OUT/upstream-format。用完整环境的所有问题时去掉 --question-cap。 |
| longmem_judge | `--data BANK/official/longmemeval --predictions OUT/hypotheses.jsonl --out RESULT.jsonl --max-calls 2 --formal-gpt` | 需 backoff 2.2.1。仅使用固定版本官方提示，裁判换为 Sol，输出属于本地诊断。 |
| interactive_generate | `tau2 --root BANK --out OUT --domain retail --case 66 --native-python PYTHON --repeat 1 --max-steps 20 --max-calls 24 --formal-gpt` | 原生协议控制交互。tau2、halo 的 `agent` 与 pare 的 `observe`、`execute` 由产品 Worker 执行。模拟用户等角色留在隔离环境。每个角色独立，调用上限跨重试、角色与轮次共享。HALO 的新轨迹需要人审。 |

BANK 指 Dara-Benchmarks 根目录。任何单题通过都不等于整个题库可复现。要报告整套成绩，先锁定任务清单、源文件版本、允许的模型与工具、预算和重复数。逐题核对提交哈希、失败分母、原生裁判和运行环境。离线对照、开发集、改预算重跑和真人待审分别记录。

### 24 项固定样本入口

以下旧版单题接口面向内部客户端。[服务端启用与限额](../../../src/harness/README.md#formal-evaluation)要求 API 与调度器使用同一份配置。默认关闭。由获准的账号读取 `GET /research/evaluations/formal/catalog`。使用 `benchmarks` 的每项设置，兼容字段 `cards` 只列出上述两项。固定题见 [注册表](../../../src/harness/research_benchmarks.py)。`POST /research/evaluations/formal/runs` 使用 `Idempotency-Key` 请求头与仅含 `suite`、`confirm_paid=true` 的请求体。题库、指令、模型配置和凭据均由服务端管理。

- 提交前看 `available`、`inputs`、`assessment_kind` 和该项的 `max_model_calls`。材料状态仅针对登记的样本和输入范围。可启动只表示初步依赖检查通过。
- 回读时先检查任务状态，再查 `result.grading`、`result.assessment` 与提交摘要。`sample` 也可能有单题判分。局部核验、待评或没有提交的结果须单列。旧回执可能没有 `result.build` 或用量信息，不能推断版本或填零。
- Spider 2.0 的固定样本需要 `official/spider2/replay` 的 SQLite 副本、固定评估器和参考结果才能比对实际查询结果。缺少这些材料时最多验证编译。DataSciBench 需 `DARA_EVAL_DATASCI_RUNTIME=wsl-ubuntu-docker` 和对应的隔离环境才能评测候选函数。

### 按题选择的材料与判分

- DataAgentBench 根据网站任务清单与固定版本的数据源发现可选题。SQLite、DuckDB 和符合受限导出格式的 PostgreSQL 使用同一项目分析入口。仅将校验后的单表快照按原字节作为 `.pgdump` 传入。不会执行原始 SQL，也不要求本机启动 PostgreSQL。问题和数据说明随任务交给模型，上游验证器与参考数据留在评分端。
- Spider2-Lite 的旧快照沿用 `replay/`，独立快照位于 `replay/<task>/`。每题单独核对数据库、评估器、比较配置和输出文件摘要。模型只拿到题目及允许的表定义。只有绑定到该题的提交在 SQLite 副本上执行并完成上游输出比较，才算任务评分。编译通过单列为组件核验。
- DataSciBench 逐题锁定提示、上游测试与指标。全部执行且满足该题要求才算组件通过。隔离环境缺失、超出支持语法、运行异常、超时与截断均保留交卷并注明未计分原因，不能据此计算整套得分。

正式桌面包内附适配代码和 Git 提交标记。本地未提交预览使用快照摘要。容器如需运行付费研究，构建时从固定的干净检出传 --build-arg DARA_EVAL_REVISION=$(git rev-parse HEAD)。题库、模拟器、模型凭据和外部评分服务另行配置，均不打包。`DARA_EVAL_FORMAL_MAX_RUNS` 限制同一部署数据库累计受理的正式任务数，所有账号共享，默认 2，允许 1 到 20。取消和失败仍计入。模型请求上限按套件区分。Gaia2 需要 DARA_EVAL_GAIA2_PYTHON 与 DARA_EVAL_GAIA2_CLOCK，MiuLife 使用 DARA_EVAL_NODE，PARE、HALO、tau2 各需 DARA_EVAL_PARE_PYTHON、DARA_EVAL_HALO_PYTHON、DARA_EVAL_TAU2_PYTHON。产品 Worker 处理被测助手的决策，模拟环境和外部裁判独立运行。题目、输入版本、实际调用、答复、独立评分和缺失条件应分别记录。

### 0.2.14 复核

运行状态、单题结果、组件结果和独立复核分别记录。版本锁定的分析任务可在用户要求完整 CSV 时传 `full_csv=true`。最多 50,000 行且至多 5 MiB，任一超限均报错。常规查询仍最多保留 10,000 行，预览大小不随导出扩大。独立解析器需要同时更新。

对已验证的 DAComp-DA 英文纯文本报告，可单独执行以下命令。TRIAL 是含 sample.json、run.json 和原始交付物的单题目录，NEW_DIR 必须不存在。BANK/official/dacomp-da 需保留原题面、对应 SQLite 和上游版本 027ccaf20f0d3743d9291fd575d9bc785a5fe3db 的 pinned.zip。旧版固定样例仍可用原来经摘要核对的分散文件。

复评从回执确定题号，再核对产品输入、报告和已有证据。题面、评分表和参考报告来自单独校验的归档。分项上限无法解析或合计与公布总分不符时，在请求模型前停止。返回分数缺项或不自洽时保留原始记录，不生成诊断分。请勿把评分材料放进求解目录。

```text
python -m environments.benchmarks.harness_product.report_judge --bank BANK/official/dacomp-da --trial TRIAL --out NEW_DIR --formal-gpt
```

该命令单独发起最多六次付费模型请求，在独立进程配置已授权的评阅模型环境。工作台不会自动运行它。原始 rubric 和五份参考报告的文本比较使用 gpt-6.2-sol low 替代上游裁判，仅基于交付报告。输出没有视觉分、全套分或官方名次。诊断保留原提交摘要，不覆盖求解回执。无凭据的常规 grade 仍沿用原协议。
