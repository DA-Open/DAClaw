"""Offline INT-1 model responses driven by the tools' actual results."""

import json
from collections import deque
from datetime import timedelta

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from .scenarios.test_p2_acceptance import ANALYSIS_ACCEPTANCE, query_results, submit_watch, written
from .watch_kit import observation


def sales_csv(version):
    return (f"net\n{19 if version == 1 else 38}\n31\n").encode()


def sales_queries(table, layout):
    count = "count(*) AS order_count"
    net = "sum(net) AS net_revenue"
    code = "'007' AS channel_code"
    columns = {
        "combined": [f"{count}, {net}, {code}"],
        "reversed-columns": [f"{net}, {count}, {code}"],
        "separate": [net, count],
        "reversed-queries": [count, f"{code}, {net}"],
    }[layout]
    return [f"SELECT {fields} FROM {table}" for fields in (*columns, "net", code)]


class PilotScript:
    def __init__(self):
        self.steps = deque()
        self.observations = []
        self.model = ScriptedModelAdapter([self.next_step], repeat_last=True)

    def next_step(self, context):
        step = self.steps.popleft()
        return step(context) if callable(step) else step

    def analysis(self, paths, queries):
        def report(context):
            outputs = query_results(context)
            answer = "\n".join(" | ".join(row) for _, row in outputs)
            evidence = "\n".join(f"- query_ref: {ref}\n  `{sql}`" for (ref, _), sql in zip(outputs, queries, strict=True))
            body = f"## Question\n{context.goal}\n\n## Answer\n{answer}\n\n## Evidence\n{evidence}"
            return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

        def submit(context):
            return result_step("分析完成", {"analysis": written(context)}, [ref for ref, _ in query_results(context)])

        self.steps.extend(tool_step(("data.connect", {"path": str(path)})) for path in paths)
        self.steps.extend(tool_step(("data.query", {"sql": sql})) for sql in queries)
        self.steps.extend((report, submit))

    def watch(self, clock):
        def write(context):
            seen = observation(context)
            self.observations.append(seen)
            recompute = seen["recompute"]
            assert not recompute["error"], recompute["error"]
            threshold = recompute["threshold"]
            ref = recompute["queries"][threshold["query_index"]]["query_ref"]
            notify = threshold["exceeds_threshold"]
            title = f"{threshold['column']} 变化"
            body = f"{threshold['column']} 从 {threshold['old']} 变为 {threshold['new']}。"
            decision = dict(schema_version="1", decision="propose_notify" if notify else "silent",
                            rationale="Compare the recomputed metric with its threshold.",
                            evidence_refs=[seen["trigger"]["ref"], ref],
                            claims=[{"query_ref": ref, **{k: threshold[k] for k in ("column", "old", "new", "delta")}}],
                            draft={"title": title, "body": body} if notify else None,
                            valid_until=(clock() + timedelta(hours=1)).isoformat() if notify else None,
                            observation_digest="Compared the selected value.", memory_proposals=[])
            return tool_step(("artifacts.write", {"name": "decision", "media_type": "application/json",
                                                  "content": json.dumps(decision, ensure_ascii=False)}))

        self.steps.extend((write, submit_watch))
