"""Package executed DAComp actions and the submitted report for the native rubric."""
import json
import re
from collections import Counter
from hashlib import sha256

from harness.contracts import Actor

from .product import ProductCase
from .session import ACTOR, SCOPE


def _same_markdown(source, proposed, markers):
    """Only literal inline HTML comments can disappear. Check code, tables and emphasis too."""
    from markdown_it import MarkdownIt

    for md in (MarkdownIt(), MarkdownIt().enable(["table", "strikethrough"])):
        tokens = md.parse(source)
        pending = Counter(markers)
        for block in tokens:
            for part in [block, *(block.children or ())]:
                if part.type == "html_inline" and pending[part.content]:
                    pending[part.content] -= 1
                    part.content = ""
                elif part.type.startswith("html") and not re.fullmatch(
                        r"<!--(?:(?!--).)*-->\s*", part.content, re.S):
                    # Raw elements can display their contents literally (e.g. textarea).
                    return False
        if any(pending.values()):
            return False
        before = md.renderer.render(tokens, md.options, {})
        after = md.render(proposed)
        # Table parsing trims trailing cell whitespace. Keep those bytes in the source.
        if re.sub(r"[ \t]+</td>", "</td>", before) != re.sub(r"[ \t]+</td>", "</td>", after):
            return False
    return True


def _reader_text(source, task, history):
    """Project only current numeric citations in the exact region covered by report_numbers."""
    from harness.results.checkers.analysis_artifacts import answer_lines
    from harness.results.checkers.analysis_evidence import NumberReference
    from harness.results.checkers.analysis_numbers import _CITATION
    from .data_delivery import verified_query_refs

    count = len(re.findall(r"<!--\s*da-ref\b", source, re.I))
    if not count:
        return source, 0, "no_citations"
    try:
        verified = verified_query_refs(task)
        start, answer = answer_lines(source)
    except ValueError:
        return source, 0, "missing_verification"
    verdict, = [v for v in task["verification"] if v["status"] == "passed" and v["result_ref"] == task["result_ref"]]
    checks = {c["id"]: c["evidence_refs"] for c in verdict["checks"] if c["status"] == "passed"}
    executed = {a.get("query_ref") for a in history
                if a["tool"] == "data.query" and a.get("status") == "succeeded" and a.get("sql")}
    eligible = verified.intersection(checks["report_numbers"], executed)
    lines = source.splitlines(keepends=True)
    markers = []
    for i, line in enumerate(answer, start):
        for match in _CITATION.finditer(line):
            marker = match[0][match[0].index("<!--"):]
            try:
                ref = NumberReference.model_validate_json(match["ref"])
                fields = json.loads(match["ref"], object_pairs_hook=list)
            except ValueError:
                return source, 0, "invalid_reference"
            if ref.query_ref not in eligible:
                return source, 0, "unbound_query"
            if ("--" in match["ref"] or len(fields) != len(NumberReference.model_fields)
                    or re.match(r"[.,]?\d|[eE][+-]?\d", line[match.end():])):
                return source, 0, "ambiguous_reference"
            markers.append(marker)
            lines[i] = lines[i].replace(marker, "", 1)
    proposed = "".join(lines)
    if len(markers) != count or not _same_markdown(source, proposed, markers):
        return source, 0, "ambiguous_markdown"
    return proposed, count, "verified_inline_comments"


def public_report(product, delivery, task):
    """Reproducible full-report view, separate from the product's shorter message."""
    from .dacomp_official import images

    report = delivery["report"]
    raw = (product / "report.md").read_bytes()
    if (not task.get("result_ref") or report["ref"] != task["result_ref"] or report["file"] != "report.md"
            or report["sha256"] != sha256(raw).hexdigest() or report["bytes"] != len(raw)):
        raise ValueError("unbound product report")
    original = raw.decode("utf8")
    text, removed, reason = _reader_text(original, task, delivery["trajectory"])
    if removed:
        try:
            unchanged = images(text) == images(original)
        except ValueError:
            # Leave rejection of unsafe links to the normal image export gate.
            unchanged = False
        if not unchanged:
            text, removed, reason = original, 0, "image_references_changed"
    content = text.encode("utf8")
    return content, dict(version=1, file="public-report.md", source_sha256=report["sha256"],
                         sha256=sha256(content).hexdigest(), bytes=len(content), removed=removed, reason=reason)


# Historical receipt verification only. Never append these to a new task.
DELIVERY_NOTE = (
    "Dara delivery instructions: The budget includes all previous messages on every turn. "
    "Reserve enough time and tokens for two separate calls. Once the evidence is available, "
    "write a concise Markdown analysis with artifacts.write. Submit it on the next turn using "
    "submit_result with the real artifact and evidence references. Do not postpone delivery for "
    "optional work. State any unresolved limitations honestly."
)

FIGURE_NOTE = DELIVERY_NOTE + (
    " If a chart adds evidence, render one with charts.render. To include it, insert "
    "![descriptive caption](chart.png) in the Markdown and pass its chart_ref as the chart "
    "artifact alongside analysis in submit_result. Omit the image link if you have no chart."
)


class DACompCase(ProductCase):
    async def project_sources(self, project_id):
        from .dacomp_snapshot import SnapshotCase, upload_snapshot

        if isinstance(self.case, SnapshotCase):
            return await upload_snapshot(self.case, self.api, project_id, self.out)
        return await super().project_sources(project_id)

    async def execute(self, retries):
        from .dacomp_diagnostics import DraftTrace

        self.model.analysis_trace = DraftTrace(self.out.parent)
        delivery = await super().execute(retries)
        if not delivery["report"]:
            return delivery
        # Read back only the public tools for this task. Do not send internal
        # verification, model thoughts or product measurement events to the judge.
        task, = self.tasks
        actor = Actor(scope_id=SCOPE, actor_id=ACTOR)
        from .dacomp_snapshot import SnapshotCase, connected_snapshot

        snapshot = (json.loads((self.out / "snapshot.json").read_bytes())
                    if isinstance(self.case, SnapshotCase) else None)
        history = []
        for step in task["steps"]:
            if step["type"] != "tool_action":
                continue
            action = {"tool": step["tool"], "status": step["status"]}
            if snapshot and step["tool"] == "data.connect" and step["status"] == "succeeded":
                response = (await self.api.get(f"/artifacts/{step['result_ref']}")).raise_for_status()
                delivery["connected_snapshot"] = connected_snapshot(response.json()["data"], snapshot)
            if step["tool"] == "data.query":
                meta = await self.system.repos.artifacts.get(actor.scope_id, step["args_ref"])
                # ToolGateway binds trajectory records by name, leaving task_id
                # unset to keep them out of user-facing result attachments.
                if meta.name != f"{task['id']}/tool_args/{step['logical_key']}":
                    raise ValueError("query came from a different task")
                args = await self.system.artifacts.read(meta.id, actor)
                action["sql"] = json.loads(args.content)["sql"]
                if step.get("result_ref") and step["status"] == "succeeded":
                    result = (await self.api.get(f"/artifacts/{step['result_ref']}")).raise_for_status().json()
                    action["query_ref"] = result["data"]["query_ref"]
                    action["observation"] = result["summary"]
            history.append(action)
        if snapshot and "connected_snapshot" not in delivery:
            raise ValueError("missing connection for checked snapshot")
        delivery["trajectory"] = history
        content, record = public_report(self.out, delivery, task)
        with (self.out / record["file"]).open("xb") as stream:
            stream.write(content)
        delivery["public_report"] = record
        return delivery


def solver_request(case, mode):
    """DAComp sends the immutable question verbatim through ProductCase.turn."""
    if mode not in ("delivery", "figure") or case.message() != case.question:
        raise ValueError("unbound DAComp solver request")
    return dict(mode=mode, official_question=case.question, submitted_text=case.message(),
                solver_input_sha256=case.fingerprint()[0])


class DACompDeliveryCase(DACompCase):
    request_mode = "delivery"

    async def turn(self, endpoint, sources, retries):
        request = solver_request(self.case, self.request_mode)
        with (self.out / "solver-request.json").open("x", encoding="utf8") as stream:
            json.dump(request, stream, ensure_ascii=False, indent=2)
        return await super().turn(endpoint, sources, retries)


class DACompFigureCase(DACompDeliveryCase):
    request_mode = "figure"

    async def execute(self, retries):
        from .dacomp_figure import export_selected
        from .dacomp_official import images

        delivery = await super().execute(retries)
        if delivery["report"]:
            refs = images((self.out / "report.md").read_text(encoding="utf8"))
            if refs:
                if refs != {"chart.png"}:
                    raise ValueError("expected one explicitly selected chart.png")
                delivery["chart_export"] = await export_selected(self, delivery)
        return delivery
