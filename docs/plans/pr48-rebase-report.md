# PR #48 rebase 验收报告

2026-12-03。`fix/harness-pilot-readiness` 从 `cb511922` rebase 到 `origin/DaraOS@f068274b`。原有两个提交按顺序重放为 `d45d8d1f`、`4b05a4c8`。五处冲突保留了 #46 的反馈语义、#47 的习惯建议和定时巡检，以及 #48 的版本冻结、暂停、共享预算和工作台。收口提交仅保留在本地。

## 合前与合后回归

| 验收版本 | 内存分区 | PostgreSQL 集成分区 | 全量通过 | 失败 / 错误 / 跳过 | 耗时 |
| --- | ---: | ---: | ---: | --- | ---: |
| 合前 `f068274b` | 961 | 352 | 1,313 | 0 / 0 / 0 | 312.15 秒 |
| 合后收口 | 982 | 368 | 1,350 | 0 / 0 / 0 | 615.52 秒 |

两轮均在 WSL Ubuntu 22.04、Python 3.11.15 和 Docker PostgreSQL 16.16 上运行 `python -m pytest tests/harness_runtime -q -n0 -o addopts="" -m "integration or not integration"`。分区数按同一检出的 `integration` 标记统计。合后将 SQLAlchemy 弃用告警提升为错误，全量通过。

合前 1,311 个用例 ID 保留，另外两项双端 SQL 回放用例随执行隔离从 `test_replay_checks_the_sql_result_and_closes_connection` 迁移为 `test_replay_checks_the_sql_result_and_reaps_executor`。两项仍断言回放结果不一致时核验失败，并验证执行子进程回收。#46 的 30 项双端验收和 26 项脚本与导出测试、#47 的 38 项习惯和建议测试全部通过。收口修复前的 23 项定向检查复现预期失败，修后定向检查通过 30 项。

[合前基线原始输出](pr48-pre-rebase-baseline.txt)

## 迁移双验

`PYTHONPATH=src python -m harness.storage.migrate heads` 只输出 `0006`，对应 `0006_suggestions.py`。用两套独立 Docker PostgreSQL 16 库验证 `0005 → 0006` 和空库直接初始化 `→ 0006`，均通过。两个库都生成 `suggestions` 表与待处理建议的唯一索引。升级库中预先写入的事件仍可读取。

## 定时巡检和物理版本

无定时的分析订阅继续由上传事件触发。定时订阅在到期时选择已登记的变化版本，沿用原有的准入、冻结、复算和核验链路。已登记数据源直接修改逻辑路径的文件不会触发复算。未纳入版本管理的订阅继续检查原路径摘要。

组合测试在内存与 PostgreSQL 上各覆盖正常和到期暂停两种情况。用 V1 建基线，通过 `PUT /datasets/versions` 发布 V2，在到期后重建服务。验收读取到的复算 revision 和物理文件均与 V2 上传返回一致，实际复算为 `219912.81 → 232944.31`，核验通过。每个场景只生成一个任务和一条待看提醒，重启后重扫及下一次巡检均未重复入队。

## 杨兴昌 review

| 项目 | 验证 |
| --- | --- |
| 待看 ack | 内存和 PostgreSQL 均验证了反向、终态互转及已撤销条目返回 HTTP 409，反馈记录保持原值。仅提交 `label` 或带当前状态提交显式评价均返回 200。#46 D6 继续覆盖合法推进时显式评价优先，工作台评价按钮只提交 `label`。 |
| Linux SQL 依赖 | 模拟加载 `libseccomp.so.2` 失败，报错明确提示安装 `libseccomp2`。核对 Dockerfile 运行层已安装，部署文档已写明。 |
| 暂停和恢复事件 | 部署文档注明 `harness:operations` 的保留和裁剪规则，确保每个暂停键最新的事件得以保留。全局暂停后停止下一次模型调用、结算在途调用并在恢复后领任务的场景在双端均通过。 |
| SQLAlchemy 弃用 | 版本查询与暂停状态查询按键读取最大的事件序号。隔离的 SQLAlchemy 2.1.9 环境中，修前一个版本场景记录到 37 条 `DISTINCT ON` 弃用告警。修后将 `SADeprecationWarning` 提升为错误，版本冻结、定时组合、暂停恢复共 3 项通过。 |

[部署文档](../../docker/harness/README.md) · [试用契约](harness-pilot-contract.md) · [SQLAlchemy 2.1 弃用说明](https://docs.sqlalchemy.org/en/21/core/selectable.html#sqlalchemy.sql.expression.Select.distinct)

## 独立工作台和静态检查

`npm run build:harness` 通过 TypeScript 检查，并以 `web/vite.harness.config.ts` 构建，产出独立 `harness.html`、JavaScript 和 CSS。构建使用 Node 24.15.0、Vite 7.3.1，产物存放在仓外验收目录。

防御性写法 grep 比较从纯 rebase 结果 `4b05a4c8` 到本轮收口增量的新增生产代码。标准输出为空，grep 退出码为 1。

```text
Closeout delta 4b05a4c8..0fb8cc8352c1ce967c4e55b5f27846e34365a2ab : 0 pattern matches (grep exit 1)
```

同一表达式检查整条 PR 时有 5 处匹配，与原远端分支的 5 行逐行一致。`git diff --check` 通过。
