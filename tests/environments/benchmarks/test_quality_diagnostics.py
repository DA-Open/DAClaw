"""Same product Worker and fixed call count, with no grader or external model."""
import re

import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import ProductCase, run_case
from harness.runtime.models import result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_source_and_join_diagnostics_reach_next_model_input(tmp_path, monkeypatch, changed):
    paths = {}
    original = ProductCase.turn
    for name in ("prior", "recent"):
        unit, scale = ("g", 1000) if changed and name == "recent" else ("kg", 1)
        rows = [f"{i},{unit},{i * scale}\n" for i in range(1, 11)]
        if changed and name == "recent":
            rows.append(rows[0])
        (tmp_path / f"{name}.csv").write_text("id,unit,mass\n" + "".join(rows))
    case = normalize("dacomp-da", {"task_id": "shipment", "question": "Check the two shipment logs.",
                                   "files": ["prior.csv", "recent.csv"]}, tmp_path)

    async def capture(self, endpoint, sources, retries):
        paths.update({item["name"]: item["path"] for item in sources})
        return await original(self, endpoint, sources, retries)

    def write(ctx):
        text = demo.tool_text(ctx)
        assert ("different_unit_labels" in text) == changed
        assert ("nonzero_scale_shift" in text) == changed
        assert ('SUM ["total"]' in text) == changed
        ref = re.findall(r"^query_ref: (\S+)", text, re.M)[-1]
        body = f"## Question\nCheck logs.\n## Answer\nSee the linked query.\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def submit(ctx):
        text = demo.tool_text(ctx)
        report = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", text)[-1]
        return result_step("Check ready.", {"analysis": report}, re.findall(r"^query_ref: (\S+)", text, re.M)[-1:])

    def steps(case, path):
        connect = tool_step(*[("data.connect", {"path": paths[f"{name}.csv"], "name": name})
                              for name in ("prior", "recent")])
        sql = "SELECT SUM(p.mass) AS total FROM prior p JOIN recent r USING(id)"
        return [connect, tool_step(("data.query", {"sql": sql})), write, submit]

    monkeypatch.setattr(ProductCase, "turn", capture)
    monkeypatch.setattr(demo, "analysis_steps", steps)
    result = await run_case(case, tmp_path / "run", max_calls=4, retries=0, url=None,
                            model_name="scripted", token_budget=55_000)
    assert result["status"] == "delivered", result["tasks"][-1]["error"]
