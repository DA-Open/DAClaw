"""Project only fixed descriptions and checked verdicts into the account-owned receipt."""

# A component grade must never change the whole-task verdict.
GRADERS = {
    "personamem-v3": ("component", "PersonaMem-v3 · 目标召回", "仅核对推荐目标召回，未运行外部语义裁判。"),
    "datascibench": ("component", "DataSciBench · 函数测试", "核对该题 10 个上游测试和 2 项指标，未计算全套成绩。"),
    "memoryagentbench": ("task", "MemoryAgentBench · substring_exact_match", "仅此检索题。"),
    "longmemeval-v2": ("component", "历史文本问答", "只核对文本答案，未评截图理解。"),
    "agentabstain": ("component", "笔记读取与澄清", "检查配对回答，未验证完整 MCP 操作。"),
    "agenticdatabench": ("task", "AgenticDataBench · compare_csv", "上游单表比较。"),
    "dsbench": ("component", "DSBench 答案比对", "仅核对单题选项或数值。"),
    "dataagentbench": ("task", "DataAgentBench · validate", "原始校验器验证当前查询的答案。"),
    "dataclawbench": ("component", "单答案一致性", "未运行上游语义裁判。"),
    "dv-world": ("component", "图表数据", "仅核对表格是否完全匹配，图形待评。"),
    "spider2": ("component", "SQL 编译", "只检查表结构上能否编译，尚未核对数据行。"),
    "pare": ("task", "PARE 原生任务终态", "按最终状态判定，接受建议不代表已执行。"),
    "tau2": ("task", "tau2 原生奖励", "仅当单次完整评估取得满分时判为通过。"),
    "gaia2-cli": ("task", "Gaia2 原生任务终态", "语义检查降级时保留未评分。"),
}

PENDING = {
    "halo": "已保存场景行动，需真人评价主动时机和帮助程度。",
    "longmemeval": "已生成回答，待独立语义评分。",
    "mempabench": "已有偏好变化前后回答，完整用户模拟与行为评分待完成。",
    "personamem-v3": "已导出可供独立回放的推荐，尚无完整推荐评分。",
    "datascibench": "仅生成候选函数。须在隔离环境执行测试。",
    "bird-interact": "完成首轮答复，仍需模拟用户、数据库与隐藏测试。",
    "miulife": "已保存模拟场景的最终状态。还需独立核验执行结果与用户授权。",
    "dacomp-da": "报告已保存，尚需独立 rubric 和 GSB 评分。",
    "gaia": "须独立核实答案与任务依据。",
    "gaia2-cli": "语义裁判未完整运行，不能用硬规则结果代替。",
}

FAILURES = {
    "closed_without_submission": "执行已提前结束，未提交可核验的结果，未评分。",
    "format_recovery_exhausted": "连续返回的动作不符合工具格式，已停止纠正。未核实任务终态。",
    "goals_pending": "仍有目标没有完成凭据，已保留本次进度。",
    "dispatch_failed": "模拟器未确认本次操作，未计为已执行。",
    "delivery_error": "未生成可独立核对的交付文件，未评分。",
    "budget_exhausted": "本次执行已用完预算，未取得可验证的提交。",
    "result_schema": "交付结构不符合任务要求，未评分。",
    "report_numbers": "报告中有数字无法由引用的查询结果核实，未评分。",
    "verification_failed": "交付未通过产品核验，未评分。",
    "model_budget_exhausted": "达到模型调用上限，任务尚未完成。",
    "shared_model_budget_exhausted": "剩余请求不足以完成下一回合，已保留进度，未评分。",
    "unverified_worker_decision": "本轮操作未通过核验，任务未提交。",
    "awaiting_simulator": "仍需模拟用户回复，未代替用户作出决定。",
    "model_error": "模型调用未完成，未取得可评分的终态。",
}


def assessment_kind(suite, *, isolated_datasci=False, replay=False):
    """Strongest available check for a fixed sample, never a verdict."""
    if suite in {"appworld", "sheet", "dabstep"} or (suite == "spider2" and replay):
        return "task"
    if suite == "datascibench" and not isolated_datasci:
        return "pending"
    return GRADERS[suite][0] if suite in GRADERS else pending(suite)["kind"]


def pending(suite):
    human = suite == "halo"
    return dict(kind="human" if human else "pending", outcome="pending",
                label="等待真人评分" if human else "等待独立评分",
                detail=PENDING.get(suite, "缺少完整评分回执，已保留交付结果。"))


def project(result, assessment):
    suite = result["suite"]
    fields = {"suite", "task", "submission_sha256", "passed"}
    if suite == "personamem-v3":
        fields.add("targets")
    if suite == "memoryagentbench" and isinstance(assessment, dict) and "metric" in assessment:
        fields.add("metric")
    if suite == "spider2" and isinstance(assessment, dict) and "execution_match" in assessment:
        fields.add("execution_match")
    if (not isinstance(assessment, dict) or set(assessment) != fields
            or any(assessment[k] != result[k] for k in ("suite", "task", "submission_sha256"))
            or not result["submission_sha256"]):
        raise ValueError("unbound assessment")
    passed = assessment["passed"]
    if passed is None:
        return
    if type(passed) is not bool or suite not in GRADERS:
        raise ValueError("invalid assessment")
    kind, label, detail = GRADERS[suite]
    if suite == "memoryagentbench" and "metric" in assessment:
        if assessment["metric"] not in ("exact_match", "substring_exact_match"):
            raise ValueError("unsupported memory metric")
        label = "MemoryAgentBench · " + assessment["metric"]
        detail = "按该题原始指标核对单次回答。"
    if suite == "spider2" and "execution_match" in assessment:
        if not passed or type(assessment["execution_match"]) is not bool:
            raise ValueError("invalid SQLite execution result")
        passed = assessment["execution_match"]
        kind, label = "task", "Spider2-Lite · SQLite 结果比对"
        detail = "SQL 编译通过。已在只读数据库副本执行，并按该题上游规则比较输出。"
    if suite == "personamem-v3":
        targets = assessment["targets"]
        if (not isinstance(targets, list) or len(targets) != 2 or not all(type(n) is int for n in targets)
                or not 0 <= targets[0] <= targets[1] <= 1000 or not targets[1]
                or passed != (targets[0] == targets[1])):
            raise ValueError("inconsistent target recall")
        detail = f"命中 {targets[0]}/{targets[1]} 个推荐目标。仅全命中算组件通过，未运行外部语义裁判。"
    outcome = "passed" if passed else "failed"
    result["assessment"] = dict(kind=kind, outcome=outcome, label=label, detail=detail)
    if suite == "memoryagentbench" and "metric" in assessment:
        result["assessment"]["metric"] = assessment["metric"]
    if kind == "task":
        result.update(grading=outcome, judge=label, official_environment=False)
