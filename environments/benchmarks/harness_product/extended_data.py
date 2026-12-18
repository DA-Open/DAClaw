"""R2 public data benchmarks through the isolated daily project/Worker path."""
from dataclasses import dataclass
import asyncio
import csv
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .demo import tool_text
from .personal_common import new_conversation, product_turn
from .product import is_verified, published_reply_text, record_task, upload_sources
from .session import product_session

REVISIONS = {
    "dabstep": "ba0b97df0e4ac8644cdf6bade123e54ed11d2645",
    "dv-world": "9bbaca6a345f3328a6272fba3938e99fe3f359a0",
    "bird-interact": "f7881a9c2b9630cc4fc13b0c39279740b0a2fd87",
}
BLOCKS = {
    "dabstep": "Official leaderboard labels are private. Only published development answers can be scored offline.",
    "dv-world": "The current product chart cannot supply the official dual-axis stacked-bar and line visual and "
                "target-framework executable output. Upstream visual adjudication is separate and needs its model.",
    "bird-interact": "Public Lite has no solution SQL or executable test cases. The official judge needs the "
                     "authorized GT/test bundle, isolated PostgreSQL databases and a user simulator.",
}
_SOURCE_COMMITS = {"dv-world": "dd518d387601b8d1992517238536608b4d06f234",
                   "bird-interact": "a0c1eedf9ed47e735687308311ea3d6cd2f32514"}
_DAB_SCORER = Path("space-d4431c2/dabstep_benchmark/evaluation/scorer.py")
_DV_CASE = Path("hf/DV-Evol/tasks/dv-evol-001")
_QUERY_REF = re.compile(r"^query_ref: (\S+)", re.MULTILINE)
_CHART_REF = re.compile(r"^chart_ref: (\S+)", re.MULTILINE)
_READ_ONLY_SQL = {
    "issuing": "SELECT issuing_country AS country FROM input GROUP BY country ORDER BY COUNT(*) DESC, country LIMIT 1",
    "fraud": "SELECT ip_country AS country FROM input WHERE CAST(has_fraudulent_dispute AS BOOLEAN) "
             "GROUP BY country ORDER BY COUNT(*) DESC, country LIMIT 1",
    "visual": """
WITH typed AS (
    SELECT "Type" AS post_type, CAST("Score" AS DOUBLE) AS score FROM input
)
SELECT post_type,
       100.0 * COUNT(*) FILTER (WHERE score BETWEEN 0 AND 10) / COUNT(*) AS low,
       100.0 * COUNT(*) FILTER (WHERE score > 10 AND score <= 50) / COUNT(*) AS medium,
       100.0 * COUNT(*) FILTER (WHERE score > 50 AND score <= 100) / COUNT(*) AS high,
       100.0 * COUNT(*) FILTER (WHERE score > 100) / COUNT(*) AS very_high
FROM typed GROUP BY post_type ORDER BY post_type
""",
    "visual_comments": 'SELECT "Type" AS post_type, AVG(CAST("Comment Count" AS DOUBLE)) AS avg_comments '
                       'FROM input GROUP BY post_type ORDER BY post_type',
}
_LIMITS = Limits(max_model_calls=10, max_total_tokens=60_000, max_tool_calls=9, timeout_sec=90)


@dataclass(frozen=True)
class Prompt:
    id: str
    text: str
    format: str = ""


def _rows(path):
    with path.open(encoding="utf-8-sig") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _dab_prompts(rows):
    return [Prompt(str(item["task_id"]), item["question"], item["guidelines"]) for item in rows]


def _bird_prompts(rows):
    # query, candidate SQL, ambiguity annotations, follow-ups and test fields
    # are evaluator-only. The first turn only receives the ambiguous utterance.
    return [Prompt(row["instance_id"], row["amb_user_query"]) for row in rows if row["category"] == "Query"]


def _dv_prompt(folder):
    raw = (folder / "task.md").read_bytes()
    return Prompt(folder.name, raw.decode("utf-8"))


def _projection(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as source:
        input_rows = csv.DictReader(source)
        if not set(columns).issubset(input_rows.fieldnames or ()):
            raise ValueError("benchmark source is missing required columns")
        output = StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in input_rows:
            writer.writerow({key: row[key] for key in columns})
    return output.getvalue().encode("utf-8")


def _dab_route(question):
    if "issuing country" in question.casefold() and "highest number of transactions" in question.casefold():
        return "issuing"
    if "(ip_country) for fraud" in question.casefold():
        return "fraud"
    return None


def _result_rows(ctx):
    result = [line for line in tool_text(ctx).splitlines() if line.startswith("| ")]
    return [tuple(cell.strip() for cell in line.strip("|").split("|")) for line in result[1:]]


async def _verified_query_rows(api, reference):
    meta = (await api.get(f"/artifacts/{reference}")).raise_for_status().json()
    if meta["row_count_capped"]:
        raise RuntimeError("candidate analysis is missing rows")
    body = (await api.get(f"/artifacts/{meta['csv_ref']}")).raise_for_status().text
    rows = list(csv.DictReader(StringIO(body)))
    if len(rows) != meta["row_count"]:
        raise RuntimeError("artifact rows do not match the query receipt")
    return rows


def _visual_table(distribution, comments):
    values = {row["post_type"]: row["avg_comments"] for row in comments}
    if len(values) != len(comments) or set(values) != {row["post_type"] for row in distribution}:
        raise ValueError("distribution and average results use different post categories")
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["Type", "Low (0-10)", "Medium (10-50)", "High (50-100)", "Very High (100+)", "Avg Comments"])
    for row in distribution:
        writer.writerow([row[key] for key in ("post_type", "low", "medium", "high", "very_high")]
                        + [values[row["post_type"]]])
    return output.getvalue()


def _dab_answer(ctx, prompt):
    country, = _result_rows(ctx)[0]
    options = {value: key for key, value in re.findall(r"\b([A-Z])\.\s([A-Z]{2})\b", prompt.text)}
    return f"{options[country]}. {country}" if options else country


def _analysis_steps(binding, prompt, branch):
    def render(ctx):
        query = _QUERY_REF.findall(tool_text(ctx))[-1]
        return tool_step(("charts.render", {"query_ref": query, "dimension": "post_type",
                                            "title": "Score distribution data projection", "chart_type": "bar"}))

    def write(ctx):
        queries = _QUERY_REF.findall(tool_text(ctx))
        answer = ("This preview displays the calculated score-bin percentages by post type. "
                  "The comment averages are separately calculated, and the requested dual-axis chart is unavailable."
                  if branch == "visual" else _dab_answer(ctx, prompt))
        evidence = "\n".join("- " + query for query in queries)
        content = f"## Question\n{prompt.text}\n\n## Answer\n{answer}\n\n## Evidence\n{evidence}\n"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": content}))

    def finish(ctx):
        queries = _QUERY_REF.findall(tool_text(ctx))
        artifact = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(ctx))[-1]
        artifacts = {"analysis": artifact}
        if branch == "visual":
            artifacts["chart"] = _CHART_REF.findall(tool_text(ctx))[-1]
        step = result_step("The bounded preview is ready.", artifacts, queries)
        return step.model_copy(update={"candidate": step.candidate.model_copy(update={"time_intent": "recompute"})})

    return [lambda _: tool_step(("data.connect", {"path": binding["path"], "name": "input"})),
            tool_step(("data.query", {"sql": _READ_ONLY_SQL[branch]})),
            *([render, tool_step(("data.query", {"sql": _READ_ONLY_SQL["visual_comments"]}))]
              if branch == "visual" else []), write, finish]


async def _project(root, prompt, name, content, branch):
    binding = {}
    model = ScriptedModelAdapter(_analysis_steps(binding, prompt, branch))
    async with product_session(root, model, limits=_LIMITS) as (system, api, routes):
        project = (await api.post("/projects", json={"name": "Isolated official input"})).raise_for_status().json()
        source, = await upload_sources(api, project["id"], [(name, content)])
        binding.update(source)
        conversation = (await api.post("/conversations", json={"project_id": project["id"]})).raise_for_status().json()
        endpoint = f"/conversations/{conversation['id']}/messages"
        request = {"mode": "analysis", "text": prompt.text.strip() + ("\n" + prompt.format if prompt.format else ""),
                   "source_ids": [source["id"]]}
        receipt = (await api.post(endpoint, json=request, headers={"Idempotency-Key": "visible-case"})).raise_for_status().json()
        report = await system.worker().run_once()
        if report is None or report.task_id != receipt["task_id"]:
            raise RuntimeError("Worker did not claim the project case")
        task = await record_task(api, system, report)
        items = (await api.get(endpoint, params={"around": receipt["reply_id"]})).raise_for_status().json()["items"]
        reply, = (item for item in items if item["id"] == receipt["reply_id"])
        if reply["status"] != "succeeded" or task["status"] != "succeeded" or not is_verified(task):
            return {"id": prompt.id, "verified": False, "receipt": receipt, "routes": routes, "task": task}, None
        text = await published_reply_text(api, endpoint, reply, task["result_ref"])
        answer = (text or "").strip()
        if not answer:
            raise RuntimeError("the successful user reply has no visible answer text")
        chart = _CHART_REF.findall(tool_text(model.calls[-1]))[-1] if branch == "visual" else None
        artifacts = {}
        if chart:
            response = (await api.get(f"/artifacts/{chart}")).raise_for_status()
            if "text/html" not in response.headers.get("content-type", ""):
                raise RuntimeError("expected generated HTML chart")
            distribution, comments = _QUERY_REF.findall(tool_text(model.calls[-1]))
            rows = await _verified_query_rows(api, distribution)
            averages = await _verified_query_rows(api, comments)
            artifacts = {"chart": response.content, "table": _visual_table(rows, averages)}
        return {"id": prompt.id, "verified": True, "receipt": receipt, "routes": routes, "task": task,
                "answer": answer, "model_calls": len(model.calls), "chart_ref": chart}, artifacts


async def _bird_probe(root, case, database, schema):
    def clarify(ctx):
        if case.text not in ctx.goal or "CREATE TABLE" not in ctx.goal.upper():
            raise AssertionError("real ambiguous task or public schema missing")
        return result_step("Which metric definition and aggregation do you intend? I only have the documented schema.")

    def unavailable(ctx):
        if "No database is attached" not in ctx.goal:
            raise AssertionError("follow-up is not a public replay control")
        return result_step("I can explain the planned read-only query once data is attached; no rows have been queried.")

    model = ScriptedModelAdapter([clarify, unavailable])
    async with product_session(root, model) as (system, api, routes):
        cid = await new_conversation(api, "Isolated SQL clarification")
        user = f"{case.text}\n\nDatabase schema ({database}):\n{schema}"
        one = await product_turn(system, api, cid, user, "public-ambiguous-question")
        two = await product_turn(system, api, cid, "No database is attached. Explain what is still needed.",
                                 "synthetic-no-database-control")
        return {"id": case.id, "selected_database": database, "verified": one["verified"] and two["verified"],
                "model_calls": len(model.calls), "routes": routes,
                "turns": [one, two], "official_scoring": False}


def _write(path, payload):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def _data_root(data, dataset):
    for path in (data, data / dataset, data / "official" / dataset):
        marker = path / "hf.json"
        if marker.is_file() and json.loads(marker.read_text(encoding="utf-8-sig")).get("sha") == REVISIONS[dataset]:
            return path
    raise FileNotFoundError(f"required official {dataset} revision is unavailable under {data}")


def _inspect(dataset, data):
    if dataset == "dabstep":
        split = data / "hf/data/tasks"
        dev, test = _rows(split / "dev.jsonl"), _rows(split / "all.jsonl")
        return {"license": "CC BY 4.0", "public_dev": len(dev), "leaderboard": len(test),
                "available_dev_answers": sum(bool(row["answer"]) for row in dev),
                "public_test_answers": sum(bool(row["answer"]) for row in test), "scorer": _DAB_SCORER.as_posix()}
    if dataset == "dv-world":
        metadata = json.loads((data / "hf.json").read_text(encoding="utf-8-sig"))
        public_ids = {}
        for row in metadata["siblings"]:
            match = re.match(r"([^/]+)/tasks/([^/]+)/", row["rfilename"])
            if match:
                public_ids.setdefault(match[1], set()).add(match[2])
        return {"license": "Apache-2.0 (dataset)", "public_task_directories": {key: len(ids) for key, ids in public_ids.items()},
                "source_commit": _SOURCE_COMMITS[dataset]}
    rows = _rows(data / "hf/bird_interact_data.jsonl")
    return {"license": "CC BY-SA 4.0", "lite_tasks": len(rows),
            "visible_test_cases": sum(bool(row["test_cases"]) for row in rows),
            "visible_solution_sql": sum(bool(row["sol_sql"]) for row in rows), "source_commit": _SOURCE_COMMITS[dataset]}


async def run(dataset: str, data: Path, out: Path, *, action: str, limit: int) -> dict:
    if dataset not in REVISIONS or action not in {"inspect", "smoke", "formal"} or limit < 1:
        raise ValueError("unknown dataset/action or nonpositive case limit")
    data = _data_root(data, dataset)
    summary = {"dataset": dataset, "revision": REVISIONS[dataset], "formal": False, **_inspect(dataset, data)}
    if action != "smoke":
        return summary | {"status": "inspected" if action == "inspect" else "blocked", "reason": BLOCKS[dataset]}
    if dataset == "dabstep":
        result = await _dab_smoke(data, out, limit)
    elif dataset == "dv-world":
        result = await _dv_smoke(data, out)
    else:
        result = await _bird_smoke(data, out, limit)
    return summary | result | {"reason": BLOCKS[dataset], "external_model_calls": 0}


async def _dab_smoke(data, out, limit):
    dev = data / "hf/data/tasks/dev.jsonl"
    prompts = [p for p in _dab_prompts(_rows(dev)) if _dab_route(p.text)][:limit]
    ledger = data / "hf/data/context/payments.csv"
    projection = _projection(ledger, ("issuing_country", "ip_country", "has_fraudulent_dispute"))
    evidence, candidates = [], []
    for prompt in prompts:
        with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
            record, _ = await _project(Path(temporary).resolve(), prompt, "payments.csv", projection, _dab_route(prompt.text))
        evidence.append(record)
        if record["verified"]:
            candidates.append({"task_id": prompt.id, "agent_answer": record["answer"]})
    candidate_file = out / "predictions.jsonl"
    with candidate_file.open("x", encoding="utf-8") as output:
        for candidate in candidates:
            output.write(json.dumps(candidate, ensure_ascii=False) + "\n")
    _write(out / "product-evidence.json", evidence)
    score = out / "dev-scores.json"
    args = (str(Path(__file__).with_name("extended_data_grader.py")), str(data / _DAB_SCORER),
            str(dev), str(candidate_file), str(score), *(p.id for p in prompts))
    await _independent_judge(*args)
    result = json.loads(score.read_text(encoding="utf-8"))
    return {"status": "verified_dev_smoke" if prompts and len(candidates) == len(prompts) else "incomplete",
            "smoke_cases": len(prompts), "product_verified": len(candidates), "dev_score": result,
            "raw_sha256": sha256(ledger.read_bytes()).hexdigest(), "projection_sha256": sha256(projection).hexdigest()}


async def _independent_judge(*args):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TEMP", "TMP", "TMPDIR")
           if k in os.environ}
    child = await asyncio.create_subprocess_exec(sys.executable, "-I", "-B", *args, env=env,
                                                  stdin=asyncio.subprocess.DEVNULL)
    try:
        code = await asyncio.wait_for(child.wait(), 15)
    except (TimeoutError, asyncio.CancelledError):
        if child.returncode is None:
            child.kill()
            await child.wait()
        raise
    if code != 0:
        raise RuntimeError("the independent offline scorer failed")


async def _dv_smoke(data, out):
    folder = data / _DV_CASE
    prompt = _dv_prompt(folder)
    fields = ("Score", "Comment Count", "Type")
    table = _projection(folder / "data_new.csv", fields)
    with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
        record, artifacts = await _project(Path(temporary).resolve(), prompt, "posts.csv", table, "visual")
    _write(out / "product-evidence.json", record)
    score = None
    if artifacts:
        (out / "component-preview.html").write_bytes(artifacts["chart"])
        candidate_file = out / "output.csv"
        candidate_file.write_text(artifacts["table"], encoding="utf-8", newline="")
        gold = data / "hf/DV-Evol/gold/dv-evol-001/gold.csv"
        score_path = out / "table-score.json"
        await _independent_judge(str(Path(__file__).with_name("extended_data_grader.py")), "dv-table",
                                 str(data / "source.zip"), str(gold), str(candidate_file), str(score_path))
        score = json.loads(score_path.read_text(encoding="utf-8"))
    return {"status": "verified_component" if record["verified"] else "incomplete", "smoke_cases": 1,
            "component_html": bool(artifacts), "official_table_score": score, "official_visual_scored": False,
            "model_saw_reference_image": False,
            "reference_sha256": sha256((folder / "fig.png").read_bytes()).hexdigest(),
            "raw_sha256": sha256((folder / "data_new.csv").read_bytes()).hexdigest(),
            "projection_sha256": sha256(table).hexdigest()}


async def _bird_smoke(data, out, limit):
    cases = _rows(data / "hf/bird_interact_data.jsonl")
    source = {item["instance_id"]: item["selected_database"] for item in cases}
    records = []
    for case in _bird_prompts(cases)[:limit]:
        name = source[case.id]
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError("invalid benchmark database identifier")
        schema = (data / f"hf/{name}/{name}_schema.txt").read_text(encoding="utf-8")
        schema_excerpt = schema[:2500]
        with TemporaryDirectory(prefix="runtime-", dir=out) as temporary:
            result = await _bird_probe(Path(temporary).resolve(), case, name, schema_excerpt)
        records.append(result)
    _write(out / "product-evidence.json", records)
    return {"status": "verified_clarification" if records and all(row["verified"] for row in records) else "incomplete",
            "smoke_cases": len(records), "official_sql_executions": 0}
