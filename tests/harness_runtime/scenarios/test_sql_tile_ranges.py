"""Controlled decisions, actual versioned DuckDB, write and verification."""

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import result_step, tool_step

from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


HISTORY = """
WITH ranked AS (
  SELECT duration, NTILE(3) OVER (ORDER BY duration, id) AS band
  FROM exposures WHERE phase = 'archive'
), bands AS (
  SELECT band, {minimum} MAX(duration) AS ceiling FROM ranked GROUP BY band
)
"""
APPLY = """
, cuts AS (SELECT *, LAG(ceiling) OVER (ORDER BY band) AS prior FROM bands)
SELECT e.duration, c.band, c.{lower}, c.ceiling
FROM exposures e LEFT JOIN cuts c ON (c.prior IS NULL OR e.duration > c.prior)
  AND e.duration <= c.ceiling
WHERE e.phase = 'incoming' ORDER BY e.duration
"""
NOTE = "NTILE range check"


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
async def test_exposure_bands_only_prompt_when_applied(tmp_path, apply):
    path = tmp_path / "exposures.csv"
    archive = [2, 4, 9, 12, 12, 18]
    incoming = [1, 4, 6, 8, 12, 18, 22]
    path.write_text("id,phase,duration\n" + "".join(
        f"{i},{phase},{v}\n" for phase, values in [("archive", archive), ("incoming", incoming)]
        for i, v in enumerate(values)), encoding="utf-8")
    sql = HISTORY.format(minimum="MIN(duration) AS observed, ")
    sql += APPLY.format(lower="observed") if apply else "SELECT * FROM bands ORDER BY band"

    def review(ctx):
        receipt = tool_texts(ctx)[-1]
        if not apply:
            assert NOTE not in receipt and "| 2 | 9 | 12 |" in receipt
            return write(ctx)
        assert "| 6 | 2 | 9 | 12 |" in receipt and "| 8 | 2 | 9 | 12 |" in receipt
        assert NOTE in receipt and "ties" in receipt and "out-of-range" in receipt
        return tool_step(("data.query", {"sql": HISTORY.format(minimum="") + APPLY.format(lower="prior")}))

    def write(ctx):
        receipt = tool_texts(ctx)[-1]
        assert NOTE not in receipt
        answer = "The archive spans overlap at a tied duration."
        if apply:
            # Replay the displayed bounds for every input, including both tails.
            lines = [line for line in receipt.splitlines() if line.startswith("| ")][1:]
            assert len(lines) == len(incoming)
            for value, line in zip(incoming, lines, strict=True):
                duration, band, lower, upper = (part.strip() for part in line.strip("|").split("|"))
                assert int(duration) == value
                expected = next((i for i, edge in enumerate([4, 12, 18], 1) if value <= edge), None)
                if expected is None:
                    assert not band and not upper
                else:
                    assert int(band) == expected and value <= int(upper)
                    assert (int(lower) < value if expected > 1 else not lower)
            answer = ("Use the first inclusive upper cut that fits, with an open lower edge. "
                      "The first band has no lower limit. Above the last cut stays unmatched. "
                      "Equal durations may straddle archive groups but incoming ties get the same band.")
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                          "content": f"## Question\nExposure bands\n## Answer\n{answer}\n## Evidence\n{query_refs(ctx)[-1]}"}))

    goal = "Show observed ranges by archive exposure band."
    if apply:
        goal += " Apply the first fitting inclusive upper cut to incoming exposures and show the rule. Keep overflow unmatched."
    script = [tool_step(("data.connect", {"path": str(path), "name": "exposures"})),
              tool_step(("data.query", {"sql": sql})), review]
    if apply:
        script.append(write)
    script.append(lambda ctx: result_step("Attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:]))
    task, _, _ = await run_analysis(tmp_path, path, script, required=["analysis"], model_calls=5, goal=goal)
    assert task.status == TaskStatus.SUCCEEDED, task.error
    assert (task.usage.model_calls, task.usage.tool_calls) == ((5, 4) if apply else (4, 3))
