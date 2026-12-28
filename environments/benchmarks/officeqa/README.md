# OfficeQA Pro (`benchmarks/officeqa/`)

Databricks 的 OfficeQA 系列是一项 grounded reasoning（基于文档检索与精确计算）benchmark，
语料为 1939–2025 年的 U.S. Treasury Bulletins 等财务文档：

| 子集 | 题数 | 说明 |
|---|---|---|
| `pro` | 133 | 默认主榜，全部为 hard |
| `full` | 246 | Pro + 113 道 easy 题 |
| `pro_v2` | 90 | 新语料（Receipts and Expenditures），泛化测试 |

每道题有唯一确定答案，99% 为数值。官方评分 `reward.py` 做标准化数值容差匹配、
多数字列表匹配和文本匹配；模型最终答案需放在 `<FINAL_ANSWER>...</FINAL_ANSWER>` 中。
本适配器原样内置官方 `reward.py`（固定到
`databricks/officeqa@7b9a3c154ef9fb40215bb67934afc43e6799de16`，Apache-2.0），
不修改评分语义。

这是一个独立 benchmark adapter（不依赖 Atropos）：用 DAClaw 的 `DAClawAgentLoop`
驱动任意 OpenAI 兼容模型，给 agent 提供 `terminal` + `file` 工具访问语料目录，
逐题运行、打分、断点续跑并汇总多容差正确率。

## 文件

| 文件 | 作用 |
|---|---|
| `bench.py` | CLI：`download` / `sample` / `run` / `summary` |
| `runner.py` | 单题执行、OpenAI 兼容 server、官方 reward 封装、汇总 |
| `reward.py` | 官方 `databricks/officeqa/reward.py`（原样拷贝） |
| `default.yaml` | 模型、数据路径、agent 与评分配置 |
| `run_eval.sh` | 在仓库根运行 `bench.py` 的包装脚本 |

## 1. 准备数据（一次性）

Hugging Face 上的 `databricks/officeqa` 和 `databricks/officeqa-pro-v2` 都是
**gated** 数据集：先在对应数据集页面申请并接受条款，再设置 `HF_TOKEN`，然后下载：

```bash
cd ~/DAClaw
# 默认 OfficeQA Pro：officeqa_pro.csv + parsed txt 语料（~460 MB）
bash environments/benchmarks/officeqa/run_eval.sh download --subset pro

# OfficeQA Full（246 题），同一份语料
bash environments/benchmarks/officeqa/run_eval.sh download --subset full

# OfficeQA Pro V2：officeqa_pro_v2.csv + parsed JSON 语料（~794 MB）
bash environments/benchmarks/officeqa/run_eval.sh download --subset pro_v2
```

下载脚本使用 `huggingface_hub`（未安装时先 `pip install huggingface_hub`），
默认写到 `~/officeqa_bench/data/`：

```
~/officeqa_bench/data/officeqa/
├── officeqa_pro.csv                       # 或 officeqa_full.csv
└── treasury_bulletins_parsed/transformed/*.txt
```

`default.yaml` 默认指向 Pro 的这两个路径。换了子集时，在 `run` 上也加
`--subset full` / `--subset pro_v2`，会自动切到该子集下载目录下的默认文件；
也可显式用 `--questions-file` / `--corpus-dir` 覆盖或直接改 YAML。Pro V2 没有
预转换的 txt，默认下载 parsed JSON；可将 `data.corpus_dir` 指向 JSON 目录，或用
上游 `corpus_scripts/` 转成文本后再跑。

## 2. 搭配模型运行

模型只需要一个 OpenAI 兼容的 chat completions 端点。通过 `--model` /
`--base-url` 指定，或写入 `default.yaml` 的 `agent` 段；API key 从
`agent.api_key_env` 指定的环境变量（默认 `OPENAI_API_KEY`）或
`~/.daclaw/.env` 读取，**不会**写入结果或日志。

```bash
cd ~/DAClaw

# 冒烟：先跑 3 题
bash environments/benchmarks/officeqa/run_eval.sh run \
    --name pro-smoke --limit 3 \
    --model deepseek-v4-pro --base-url http://127.0.0.1:18081/plan/v1

# 全量 Pro（133 题）；可开并发
bash environments/benchmarks/officeqa/run_eval.sh run \
    --name pro-dsv4pro --workers 2 \
    --model deepseek-v4-pro --base-url http://127.0.0.1:18081/plan/v1

# 指定题目 / 难度 / 随机抽样
bash environments/benchmarks/officeqa/run_eval.sh run --name some-hard \
    --model <model> --base-url <url> --difficulty hard --uids UID0001,UID0013

# 查看/重算汇总（不重新调用模型）
bash environments/benchmarks/officeqa/run_eval.sh summary --name pro-dsv4pro
```

断点续跑：同一个 `--name` 重跑会跳过 `status=ok` 的题，自动重试 `error`/`timeout`
的题；`--force` 全部重跑。同一 run 名切换模型会被拒绝（除非 `--force`），避免混合结果。
`sample` 子命令可先列出将要运行的题。

## 3. 评分与输出

每道题独立目录，全部写在 `~/officeqa_bench/runs/<name>/`：

```
runs/<name>/
├── config.json            解析后的配置、选题清单（无密钥）
├── <uid>/result.json      状态、分数、抽取答案、ground truth、工具错误、token 用量、耗时
├── <uid>/messages.json    完整对话（OpenAI 消息格式）
├── summary.csv            每题一行
└── summary.json           总体正确率 / 各容差正确率 / 按难度分组
```

结果状态：

- `ok`：agent 正常结束或达到 `max_agent_turns`，按最终回复中的 `<FINAL_ANSWER>` 评分；
  未给出可评分答案记 0 分，计入分母。
- `timeout`：超过 `run.task_timeout`，记 0 分并计入分母，可用同一 run 名重跑。
- `error`：基础设施/API 错误（未得分），**不计入正确率分母**，在 summary 中单独统计并
  可用同一 run 名重跑。

`scoring.tolerance` 默认 `0.0`（官方 `score_answer` 默认精确匹配）。summary 还会同时
报告 `report_tolerances`（默认 0.0 / 0.1% / 1% / 5%）下的正确率，便于与论文的不同
容差口径对照。数值单位（million/billion 等）按上下文比较，文本/日期与多数字列表按
官方 `reward.py` 规则处理。

## 配置要点（`default.yaml`）

- `agent.base_url` / `agent.model` / `agent.api_key_env`：被测模型端点与密钥变量名。
- `agent.enabled_toolsets`：默认 `["terminal", "file"]`；如需联网检索外部汇率等，可加
  `"web"`（需要对应搜索凭据）。
- `agent.max_agent_turns`、`agent.agent_temperature`、`agent.max_token_length`：
  单题 LLM 调用上限与采样参数。
- `agent.terminal_backend`：默认 `local`（每题工作目录为临时目录，通过 `corpus/`
  符号链接访问语料，题间隔离，结束后清理；`run.keep_workspaces` 可保留）。
- `scoring.tolerance` / `scoring.report_tolerances`：主容差与汇总容差。
- `run.workers`：并发题数；每个题有独立的 task_id 和本地工作目录。
