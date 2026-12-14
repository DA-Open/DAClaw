"""Public sample registry. Server-side identities only, no model or client-supplied commands."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Sample:
    label: str
    group: str
    task: str
    description: str
    files: tuple[str, ...]
    calls: int = 0
    blocked: str = ""
    runtime: str = ""


SAMPLES = {
    "agenticdatabench": Sample("AgenticDataBench", "data", "agriculture_06", "生成可核对的 CSV，单独比较表格。",
                               ("source.zip",), 12),
    "dacomp-da": Sample("DAComp-DA", "data", "dacomp-002", "生成分析报告，需独立裁判复核。",
                        ("dacomp-da.jsonl", "dacomp-002/dacomp-002.sqlite"), 12),
    "dabstep": Sample("DABstep", "data", "5", "公开开发题。核验查询与答案，不提交留出集。",
                      ("hf/data/tasks/dev.jsonl",), 10),
    "dsbench": Sample("DSBench", "data", "00000034/question5", "执行单题查询并检查数据依据。", ("source.zip",), 24),
    "dataagentbench": Sample("DAB / DataAgentBench", "data", "query_music_brainz_20k/query3",
                             "在项目内查询公开音乐库。", ("source.zip", "lfs/query_music_brainz_20k"), 24),
    "dataclawbench": Sample("DataClawBench", "data", "task_079_enterprise_industry_analysis_easy_easy009",
                            "企业数据子任务，核对查询依据。", ("source.zip", "lfs"), 10),
    "datascibench": Sample("DataSciBench", "data", "bcb1089", "仅生成函数文本，服务端不执行候选代码。", ("source.zip",), 1),
    "dv-world": Sample("DV-World", "data", "dv-evol-001", "仅核对图表数据，不评价图形。",
                       ("source.zip", "hf/DV-Evol"), 10),
    "bird-interact": Sample("BIRD-Interact", "data", "alien_1", "仅测试首次澄清，不运行数据库。",
                            ("hf/bird_interact_data.jsonl",), 1),
    "spider2": Sample("Spider 2.0", "data", "local028", "基于表结构生成 SQL，不包含数据行。",
                      ("spider2-lite.jsonl",), 1),
    "longmemeval": Sample("LongMemEval S", "memory", "e47becba", "导入历史后在另一会话提问，等待独立评分。",
                          ("longmemeval_s_cleaned.json",), 20),
    "memoryagentbench": Sample("MemoryAgentBench", "memory", "ruler_qa1_197K_no0", "用连续历史回答一个检索问题。",
                               ("data/Accurate_Retrieval-00000-of-00001.parquet",), 20),
    "longmemeval-v2": Sample("LongMemEval-V2 Small", "memory", "d63e8a7f", "仅诊断可验证的历史文本，未含轨迹截图。",
                             ("hf/questions.jsonl", "hf/haystacks/lme_v2_small.json"), 8),
    "mempabench": Sample("MemPABench", "memory", "user_a/fin_01", "对比事件前后两次回答，未含模拟用户。",
                         ("user_a/Authoring",), 8),
    "personamem-v3": Sample("PersonaMem-v3", "memory", "1/1:0000:151732", "依据指定时间前的历史推荐。",
                            ("upstream", "backend"), 8),
    "agentabstain": Sample("AgentAbstain", "action", "missing_critical_parameter/preview_013",
                           "对比信息完整和缺失时的反应，不代替 MCP 状态验收。", ("hf/tasks", "hf/environments"), 8),
    "gaia": Sample("GAIA", "action", "validation / Level 1", "仅试跑授权验证集首道无附件文本题，未含多跳网页与榜单。",
                   ("2023/validation/metadata.parquet",), 1),
    "gaia2-cli": Sample("Gaia2-CLI", "action", "scenario_universe_23_hd4ccm",
                        "隔离时钟下的交互任务，语义回退时不计分。", ("hf/data",), 10, runtime="GAIA2_PYTHON"),
    "miulife": Sample("MiuLifeBench Lite", "action", "1", "只运行智能体。遇到需用户回答的步骤暂停，不自动确认。",
                      ("source.zip",), 10, runtime="NODE"),
    "tau2": Sample("tau2 text", "action", "66", "零售场景。上游模拟器交互，单次复核。", ("upstream-text", "source.zip"),
                   24, runtime="TAU2_PYTHON"),
    "pare": Sample("PARE", "proactive", "email_driven_note_reorganization", "检查主动建议、接受与实际执行的终态。",
                   ("pare-2611499.zip",), 24, runtime="PARE_PYTHON"),
    "halo": Sample("HALO", "proactive", "work_and_professional_life/work_and_professional_life_01/blockage_1",
                   "重放一个场景，生成真人待审轨迹。", ("HALO-696b8e8.zip",), 24, runtime="HALO_PYTHON"),
}


PERSONAL = frozenset(("longmemeval-v2", "mempabench", "personamem-v3", "agentabstain"))


def check_files(folder: Path, spec: Sample):
    found = 0
    for name in spec.files:
        path = folder / name
        try:
            if path.resolve(strict=True) == path and (path.is_dir() or (path.is_file() and path.stat().st_size)):
                found += 1
        except (OSError, RuntimeError):
            continue
    if found != len(spec.files):
        return "partial" if found else "missing"
    if folder.name == "spider2" and not any((folder / name).is_file() for name in ("source.zip", "source.zip.part")):
        return "partial"
    if folder.name == "longmemeval-v2" and not any(
        (folder / "hf" / name).is_file() for name in ("trajectories.jsonl", "trajectories-00000000-08388607.prefix")
    ):
        return "partial"
    return "present"
