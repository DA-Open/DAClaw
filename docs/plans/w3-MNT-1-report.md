# W3 MNT-1 双端 CI 与维护验收

2026-12-04，冻结基线 `16557ae2182989b34e0f204c9feb25e6df3796bc`。

已在干净本地环境复现两个 job。测试在 WSL Ubuntu 22.04、Python 3.11.15、pytest 9.2.0 下实跑，PG 组连接本任务独立的 Docker PostgreSQL 16.16。GitHub Actions 首次云端运行待获授权开 PR 后确认。

| CI job | tests | passed | failed | errors | skipped | pytest_rc | 基线保留 | 新增 | 删减 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `harness-memory` | 1028 | 1028 | 0 | 0 | 0 | 0 | 1024 | 4 | 0 |
| `harness-pg16` | 404 | 404 | 0 | 0 | 0 | 0 | 404 | 0 | 0 |

用同版本 pytest 的 JUnit `classname` 和 `name` 逐项对照，合计保留冻结基线全部 1,428 项。四项新增均来自 SQL 除号回归，其中一项验证日期字面量间的除法，三项验证真实路径字面量仍被拒绝。基线仅装 `.[harness,dev]` 的原始 JUnit 中，内存组 999 通过、25 失败，PG 组 380 通过、24 失败，两组跳过与错误均为 0。基线失败涉及缺失的旧数据读取依赖、其下游用例以及 SDK 测试夹具兼容性，原始结果完整留存。

## CI 与依赖

工作流对 `DaraOS` 和 `hermes_demo` 上的 `push` 以及以这两个分支为目标的 `pull_request` 运行双端 CI。本地解析验证了两个 job、PG16 服务配置，以及全部 Action 的 40 位 SHA。应用迁移命令输出唯一 head `0006`。

```bash
PYTHONPATH=src python -m pytest tests/harness_runtime -q -n0 -o addopts="" -m "not integration" --junitxml=junit-memory.xml
PYTHONPATH=src python -m pytest tests/harness_runtime -q -n0 -o addopts="" -m integration --junitxml=junit-pg16.xml
```

两组使用 YAML 中的原样命令，pytest 步骤记录并返回原始退出码，汇总步骤解析 JUnit 后将实测计数写入日志和 `$GITHUB_STEP_SUMMARY`。用真实 pytest 在临时用例上验证了失败和空收集分别保留退出码 1 和 5，且一次通过加一次跳过时汇总门禁依然失败，夹具错误同样被拦截。

按 `uv pip install -e ".[harness,dev]"` 干净安装后实际解析到 `openai==2.54.0`。`tests/harness_runtime/unit/test_model_adapters.py::test_responses_round_trip_keeps_reasoning_items` 在构造合成 `Response` 时复现 `usage.input_tokens_details.cache_write_tokens` 缺失。仅为夹具补入 `cache_write_tokens=0`，原测试断言全部保留，模型适配器定向回归 19 项通过。旧 SQLite 和 Excel 读取另需 `pandas` 与 `openpyxl`。CI 在原安装命令后补装 `data` extra 已声明的这两个依赖范围，实际版本为 `pandas==2.3.3` 和 `openpyxl==3.1.5`。相关旧文件读取和下游主动分析定向用例 5 项通过。

## 两项维护改动

- `85ba6832a72d465f52486fd6686f41ad1bac16de` 单独摘取 `9d79f215f08fe5ee731b483591587c50a1bc60d0`，范围仅涉及 `data.py` 与 `test_data_connector.py`。
- `1f2d011d220f8dcaa951e9dc550b54453d45236a` 将 PG 标签条件改用 `any_()`。PG16 上实际验证了多标签精确匹配、大小写折叠、子串拒绝，以及按匹配得分和更新时间排序。两种写法生成相同的 PostgreSQL `= ANY (...)` 条件。项目依赖范围内实际安装的 SQLAlchemy 为 `2.0.58`，PG 定向用例将 `SADeprecationWarning` 升格为错误后仍通过。旧数组比较器从 2.1 开始弃用。[SQLAlchemy 2.1 类型文档](https://docs.sqlalchemy.org/en/21/core/type_basics.html#sqlalchemy.types.ARRAY.Comparator.any)

综合定向回归 72 项通过、0 跳过。相对冻结基线的防御性编程静态 grep 为 0 命中，变更均在 MNT-1 白名单内。PG16 全量日志保留了 pytest `record_property` 与默认 `xunit2` 的警告，JUnit 测试 ID 对照完整通过。

## 验证产物

本次 `outputs/w3-sim1-mnt1-2026-12-04/mnt1/` 保留两个 job 的 pytest 日志、步骤汇总和 JUnit XML，以及 `install-ci.log`、`junit-comparison.txt`、`workflow-negative-checks.log`、`targeted.log` 和 `pg-any-strict.log`。原始基线 JUnit 在同批次 `baseline/`。
