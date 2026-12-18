"""Fixed offline capability checks. No caller-supplied code, answer keys or model endpoints."""
import argparse
import asyncio
import json
import math
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from harness import cross_app
from harness.evaluation_profile import ProductProfile, isolated_profile
from harness.personal.memory_lookup import analysis_pack
from harness.contracts import AgentRole, FeatureFlags

from . import demo, events, memory_check, replan, workbook
from .inputs import Case, Unsupported, normalize
from .product import digest, is_verified, run_case, write_json

TRACE = {
    "replan": ["核对日历和待办", "舍弃过期计划，冲突后重排并回读", "核对站内提醒与重复执行"],
    "data": ["上传合成表到隔离项目", "执行数据查询与引文验证", "回读回答和报告"],
    "memory": ["从对话提出偏好并确认", "在新对话检查召回与修改", "忘记后再次提问并核对回复"],
    "events": ["建立模拟日程基线", "推进时钟并更新日程", "复查通知与重复投递"],
    "sheet": ["整理样例输入为两张带表头的表", "通过项目对话跨表求和", "核对回复、报告和独立重算值"],
}
DETAIL = {
    "replan": "模拟改期和写入冲突，回执丢失后回读确认。待办只改一次，站内只提醒一次。",
    "data": "已核对查询、引文、交付报告和可见答案中的合计值。",
    "memory": "已核对五次独立对话中的偏好变化、记忆引用与可见回复。使用脚本模型。",
    "events": "模拟日程变更后仅记录一条站内通知，未调用外部应用。",
    "sheet": "已核对双表分析和原件副本的独立重算结果。未测试原版式编辑或官方题目。",
}
ARTIFACTS = {"sheet": ["source.xlsx", "edited.xlsx", "recalculated.xlsx", "input.xlsx", "answer.txt", "report.md"],
             "data": ["answer.txt", "report.md"]}


# A case without a product path cannot pass, even if an independent oracle succeeded.
_DIALOGUE = ("POST /conversations", "POST /conversations/{cid}/messages",
             "GET /conversations/{cid}/messages", "GET /tasks/{task_id}/trace")
_ANALYSIS = (*_DIALOGUE, "POST /projects", "POST /foreground/projects/{pid}/uploads",
             "GET /projects/{project_id}/sources", "GET /artifacts/{artifact_id}",
             "GET /conversations/{cid}/messages/{message_id}/artifacts/{artifact_id}/view")
_SCHEDULE = ("GET /conversations/dara", "POST /me/scheduled-tasks", "GET /me/scheduled-tasks/{task_id}/runs",
             "GET /conversations/{cid}/messages", "GET /conversations/{cid}/reminders/{mid}")
REQUIRED_ROUTES = {"data": _ANALYSIS, "sheet": _ANALYSIS, "memory": _DIALOGUE * 5,
                   "events": _SCHEDULE, "replan": (*_SCHEDULE, "PATCH /me/scheduled-tasks/{task_id}",
                                                   "GET /me/scheduled-tasks")}


def product_path(key, result):
    from collections import Counter

    routes = result.get("product_routes")
    required = REQUIRED_ROUTES.get(key)
    return bool(required and isinstance(routes, list) and Counter(required) <= Counter(routes))


async def execute(key, root, out):
    with TemporaryDirectory(dir=out.parent) as scratch:
        if key == "data":
            target = "seats-direct"
            suite, row = next((suite, row) for suite, row in demo.cases(Path(scratch))
                              if row.get("task_id", row.get("question_id")) == target)
            case = normalize(suite, row, Path(scratch))
            return await run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted")
        if key == "sheet":
            # Keep the reference calculation and all labels out of the product input.
            reference = workbook.exercise(root, Path(scratch))
            data = workbook.analysis_input((Path(scratch) / "source.xlsx").read_bytes())
            case = Case("dacomp-da", "worksheet-sum", "Sum the amounts from both visible worksheets.",
                        data=(("input.xlsx", data),))
            result = await run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted")
            (out / "input.xlsx").write_bytes(data)
            for name in ("source.xlsx", "edited.xlsx", "recalculated.xlsx"):
                (Path(scratch) / name).rename(out / name)
            return result | {"reference": reference}
        out.mkdir()
        if key == "memory":
            return await memory_check.exercise(Path(scratch))
        if key == "replan":
            return await replan.exercise(Path(scratch), root)
        if key == "events":
            return await events.exercise(Path(scratch), root)
        raise Unsupported("missing product exercise")


def verify_case(key, out, expected, profile=None):
    from zipfile import BadZipFile

    try:
        return _check_case(key, out, expected, profile)
    except (OSError, KeyError, IndexError, AttributeError, TypeError, ValueError, BadZipFile):
        return False


def _check_case(key, out, expected, profile):
    if key not in TRACE or out.resolve() != out:
        return False
    files = ["result.json", *ARTIFACTS.get(key, ())]
    if any((out / file).resolve() != out / file for file in files):
        return False
    raw = (out / "result.json").read_bytes()
    if digest(raw) != expected:
        return False
    result = json.loads(raw)
    for file in files[1:]:
        if digest((out / file).read_bytes()) != result["artifacts"][file]:
            return False
    if profile is not None and result["product_profile"] != profile:
        return False
    if not product_path(key, result):
        return False
    if key == "memory":
        return memory_check.check(result)
    if key == "replan":
        return replan.check(result)
    if key == "events":
        return events.check(result)
    if key not in ("data", "sheet") or result["status"] != "delivered":
        return False
    task, = result["tasks"]
    flags = FeatureFlags.model_validate(ProductProfile.model_validate(result["product_profile"]).flags)
    if task["effective_capability"] != analysis_pack(task["requested_capability"], AgentRole.MAIN, flags):
        return False
    tools = {s["tool"] for s in task["steps"] if s["type"] == "tool_action" and s["status"] == "succeeded"}
    if (task["status"] != "succeeded" or not is_verified(task)
            or not task["effective_capability"].startswith("data_analysis@")
            or not {"data.connect", "data.query", "artifacts.write"} <= tools
            or not result["model_inputs"] or any(call["blocked_fixture_label"] for call in result["model_inputs"])
            or result["receipt"]["id"] != result["link"]["reply_id"] or result["report"]["ref"] != task["result_ref"]
            or result["receipt"]["visible_answer"]["sha256"] != result["artifacts"]["answer.txt"]
            or result["report"]["sha256"] != result["artifacts"]["report.md"]):
        return False
    answer = (out / "answer.txt").read_text(encoding="utf8").strip()
    if key == "data":
        return answer == "For 2030-04, there are 9 confirmed seats."
    if not workbook.check(out) or result["sources"][0]["sha256"] != result["artifacts"]["input.xlsx"]:
        return False
    _, _, expected_sum = workbook.probe((out / "source.xlsx").read_bytes())
    match = re.fullmatch(r"Total amount: (-?[0-9]+(?:[.][0-9]+)?)[.]", answer)
    return bool(match and math.isclose(float(match[1]), expected_sum, abs_tol=1e-9))


def verify(run):
    try:
        return _check_run(run)
    except (OSError, TypeError, KeyError, ValueError, AttributeError):
        return False


def _check_run(run):
    summary = json.loads((run / "summary.json").read_bytes())
    manifest = json.loads((run / "run.json").read_bytes())
    rows = summary["cases"]
    if manifest["cases"] != [row["id"] for row in rows]:
        return False
    return (summary["official_judge"] is False and summary["model"] == "scripted"
            and 1 <= len(rows) <= 2 and len(rows) == len({r["id"] for r in rows}) == summary["denominator"]
            and all(r["status"] == "delivered" and r["verified"] is True
                    and verify_case(r["id"], run / r["id"], r["sha256"], manifest["product_profile"]) for r in rows))


async def run(root, output, cases):
    if not 1 <= len(cases) <= 2 or len(set(cases)) != len(cases) or not set(cases) <= TRACE.keys():
        raise ValueError("select one or two distinct registered cases")
    root = root.resolve(strict=True)
    output = output.absolute()
    if output.resolve() != output or output.parent != root / "runs":
        raise ValueError("invalid run path")
    output.mkdir(parents=True, mode=0o700, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError("run must be empty")
    profile = isolated_profile().model_dump(mode="json")
    summary = dict(denominator=len(cases), official_judge=False, model="scripted", cases=[])
    write_json(output / "run.json", {"cases": cases, "max_adapter_calls": 8, "official_judge": False,
               "product_profile": profile,
               "cross_app_sha256": digest(Path(cross_app.__file__).read_bytes()),
               "modules": {f.name: digest(f.read_bytes()) for f in sorted(Path(__file__).parent.glob("*.py"))}})
    for key in cases:
        start = time.monotonic()
        out = output / key
        item = dict(id=key, verified=False, status="failed", trace=[], model_calls=0,
                    tool_actions=0, sha256=None, detail="验证未通过，请检查本地运行记录。")
        try:
            result = await execute(key, root, out)
            result.setdefault("product_profile", profile)
            item.update(model_calls=result.get("adapter_calls", 0), tool_actions=result.get("tool_actions", 0))
            result["artifacts"] = {f: digest((out / f).read_bytes()) for f in ARTIFACTS.get(key, ())
                                   if (out / f).is_file()}
            write_json(out / "result.json", result)
            item["sha256"] = digest((out / "result.json").read_bytes())
            if verify_case(key, out, item["sha256"], profile):
                item.update(status="delivered", verified=True, trace=[*TRACE[key],
                            f"已核对 {len(set(result['product_routes']))} 个日常接口的成功回执"], detail=DETAIL[key])
                if key == "events" and result["calendar"] == "gaia2-cli-replay":
                    item["detail"] = "回放 Gaia2 CLI 模拟日历的改期记录，仅生成一条站内通知。未执行官方评测题。"
        except (Unsupported, ModuleNotFoundError):
            item.update(status="unsupported", detail="缺少此项验证所需的样例或运行环境。")
        except Exception as exc:
            # A failed probe stays in the denominator. Never expose host paths or raw tool output.
            write_json(output / f"{key}-failure.json", {"exception": type(exc).__name__})
        item["elapsed_ms"] = round(1000 * (time.monotonic() - start))
        summary["cases"].append(item)
    write_json(output / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    launch = commands.add_parser("run")
    launch.add_argument("--root", required=True, type=Path)
    launch.add_argument("--output", required=True, type=Path)
    launch.add_argument("--cases", choices=tuple(TRACE), nargs="+", required=True)
    commands.add_parser("verify").add_argument("--run", type=Path, required=True)
    commands.add_parser("prepare-sheet").add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "run":
        asyncio.run(run(args.root, args.output, args.cases))
    elif args.action == "prepare-sheet":
        workbook.provision(args.root.resolve(strict=True))
    elif not verify(args.run.resolve(strict=True)):
        parser.error("run incomplete or artifact verification failed")


if __name__ == "__main__":
    main()
