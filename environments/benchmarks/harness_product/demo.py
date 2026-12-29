"""Small invented jobs. Never selected for caller-supplied benchmark data."""
import json
import re

from harness.runtime.models import result_step, tool_step
from harness.runtime.models.base import ModelError


CANARIES = ("PRIVATE-GOLD-CANARY", "PRIVATE-RUBRIC-CANARY", "EVIDENCE-LABEL-CANARY")


def cases(data_root):
    (data_root / "ledger.csv").write_bytes(b"seats\n2\n7\n")
    local = {"files": ["ledger.csv"], "question": "For 2030-04, how many confirmed seats are there?"}
    yield "dacomp-da", local | {"task_id": "seats-direct", "rubric": CANARIES[1]}
    yield "dacomp-da", local | {"task_id": "seats-workflow", "transform": "Prepare the total of nonnegative seats."}
    yield "dacomp-da", local | {"task_id": "wrong-citation"}
    yield "dacomp-da", local | {"task_id": "unavailable-source"}
    (data_root / "legacy.sqlite").write_bytes(b"not an exported SQLite snapshot")
    yield "dacomp-da", local | {"task_id": "sqlite-original", "files": ["legacy.sqlite"]}
    archivist = {
        "question": "What is the archive accession for the oak sample?",
        "question_date": "2030/04/03 (Wed) 12:00",
        "answer": CANARIES[0],
        "answer_session_ids": [CANARIES[2]],
        "haystack_session_ids": [CANARIES[2]],
        "haystack_dates": ["2030/04/01 (Mon) 12:00"],
        "haystack_sessions": [[
            {"role": "user", "content": "The oak sample is tracked under accession OAK-RIVER."},
            {"role": "assistant", "content": "I noted that accession in the project discussion.", "has_answer": True},
        ]],
    }
    yield "longmemeval", archivist | {"question_id": "oak-recall"}
    yield "longmemeval", archivist | {"question_id": "oak-retry"}
    yield "longmemeval", archivist | {"question_id": "oak-abs", "haystack_sessions": [[]]}


def tool_text(context):
    return "\n".join(message["content"] for message in context.messages if message["role"] == "tool")


def query_parts(context):
    output = tool_text(context)
    query = re.findall(r"^query_ref: (\S+)", output, flags=re.M)[-1]
    _, row = re.findall(r"^\| .+", output, flags=re.M)[-2:]
    return (query, *[cell.strip() for cell in row.strip("|").split("|")])


def draft(context, goal, *, bad=False, workbook=False):
    query, period, amount = query_parts(context)
    if bad:
        amount = str(int(amount) + 1)
    citation = {"label": "confirmed_seats", "query_ref": query, "column": "seats", "row": 0, "period": period}
    markdown = (f"## Question\n{goal}\n\n## Answer\nFor {period}, there are {amount}<!-- da-ref: "
                f"{json.dumps(citation)} --> confirmed seats.\n\n## Evidence\n- {query}\n")
    if workbook:
        citation.update(label="total_amount", column="amount")
        markdown = (f"## Question\n{goal}\n\n## Answer\nTotal amount: {amount}<!-- da-ref: "
                    f"{json.dumps(citation)} -->.\n\n## Evidence\n- {query}\n")
    return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": markdown}))


def submit_analysis(context):
    receipt = next((m["content"] for m in reversed(context.messages)
                    if m.get("kind") == "analysis_submission_receipts"), None)
    if receipt:
        artifacts, refs = receipt.split("Artifact IDs: ", 1)[1].split(". Current query receipt IDs: ", 1)
        artifact = json.loads(artifacts)["analysis"]
        query, = json.loads(refs)
    else:
        query, _, _ = query_parts(context)
        artifact = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(context))[-1]
    step = result_step("Analysis completed.", {"analysis": artifact}, [query])
    if any(check.id == "analysis_time_evidence" for check in context.acceptance.checks):
        # Both fixtures ask for a fresh calculation from the uploaded file.
        step = step.model_copy(update={"candidate": step.candidate.model_copy(update={
            "time_intent": "recompute", "memory_refs": []})})
    return step


def transform_steps(path):
    def finish(context):
        ref = re.findall(r"transform_manifest: (art_[a-zA-Z0-9]+)", tool_text(context))[-1]
        return result_step("Prepared the total.", {"transform_manifest": ref})

    return [
        tool_step(("de.run_pipeline", {
            "sources": {"arrivals": path},
            "models": [
                {"name": "valid", "layer": "stg", "sql": "SELECT seats FROM source('arrivals') WHERE seats >= 0"},
                {"name": "capacity", "layer": "fct", "sql": "SELECT SUM(seats)::BIGINT AS seats FROM ref('valid')"},
            ],
            "output_model": "capacity",
        })),
        finish,
    ]


def analysis_steps(case, path, *, prepared=False):
    if case.id == "unavailable-source":
        # The next model input lets the authorized trace recover the refused tool.
        return [
            tool_step(("data.connect", {"path": "unshared.csv", "name": "ledger"})),
            result_step("No authorized data arrived.", artifacts={}),
        ]
    measure = "seats" if prepared else "SUM(seats)::BIGINT AS seats"
    query = "SELECT '2030-04' AS period, " + measure + " FROM ledger"
    workbook = case.id == "worksheet-sum"
    if workbook:
        query = ("SELECT 'sample' AS period, SUM(amount) AS amount FROM "
                 "(SELECT amount FROM ledger UNION ALL SELECT amount FROM ledger_rest)")
    return [
        tool_step(("data.connect", {"path": path, "name": "ledger"})),
        tool_step(("data.query", {"sql": query})),
        lambda context: draft(context, case.question, bad=case.id == "wrong-citation", workbook=workbook),
        submit_analysis,
    ]


def text_steps(case, *, retry=False):
    def respond(context):
        user_input = "\n".join(message["content"] for message in context.messages if message["role"] == "user")
        archive = next((match.group(1) for match in re.finditer(r"accession ([A-Z]+-[A-Z]+)\.", user_input)), None)
        return result_step(archive or "The provided history does not establish the accession.")

    if case.id == "oak-retry" and not retry:
        return [ModelError("synthetic transient response failure", retryable=True)] * 7
    return [respond]
