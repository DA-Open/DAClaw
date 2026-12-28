from base64 import b64encode
from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import official_dv_observation as obs
from environments.benchmarks.harness_product import official_dv_sample as sample
from environments.benchmarks.harness_product.official_dv_visual import grade_issue


@pytest.mark.parametrize("size", [5, 100000])
def test_only_observed_image_pages_are_delivered(size):
    body = b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * size).decode()
    starts = []

    def step(action):
        if action.filepath == "fig.png":
            uri = obs.PREFIX + body
            return (uri if len(uri) <= 60000 else uri[:60000] + obs.TRUNCATED), False
        start = (60000 - len(obs.PREFIX)) + len(starts) * obs.PAGE
        assert f"data[{start}:{start + obs.PAGE}]" in action.code
        assert "open('fig.png','rb')" in action.code
        starts.append(start)
        return json.dumps([start, len(body), body[start:start + obs.PAGE]]), False

    def load(file_path):
        return SimpleNamespace(filepath=file_path)

    result = obs.read_figure(step, load, SimpleNamespace)
    assert result["image"] == body
    assert bool(starts) == result["truncated_by_generic_step"]
    assert len(result["observations"]) == len(starts) + 1
    assert all(page["length"] <= 60000 for page in result["observations"])


def test_missing_page_does_not_fall_back_to_a_file():
    first = (obs.PREFIX + "A" * 60000)[:60000] + obs.TRUNCATED
    calls = iter([first, json.dumps([0, 61000, "A"])])
    with pytest.raises(ValueError, match="Inconsistent"):
        obs.read_figure(lambda _: (next(calls), False), SimpleNamespace, SimpleNamespace)


@pytest.mark.parametrize("available, actions, complete", [(1,1,False), (2,1,False), (4,2,False), (5,4,True)])
def test_live_preview_accounts_pages_and_leaves_finish_when_possible(available, actions, complete):
    start = 60000 - len(obs.PREFIX)
    encoded = b64encode(b"\x89PNG\r\n\x1a\n" + b"x"*131000).decode()
    calls = []
    def step(command):
        calls.append(command)
        if len(calls) == 1:
            return obs.PREFIX + encoded[:start] + obs.TRUNCATED, False
        offset = start + (len(calls)-2)*obs.PAGE
        return json.dumps([offset,len(encoded),encoded[offset:offset+obs.PAGE]]), False
    result = obs.read_figure(step, SimpleNamespace, SimpleNamespace, filename="preview.png",
                             available=available, allow_incomplete=True)
    assert len(calls) == len(result["observations"]) == actions
    if complete:
        assert result["image"] == encoded
    else:
        assert "image" not in result
        assert result["remaining_pages"] == (2 if actions == 2 else None)


def test_zero_is_a_valid_grade_only_with_completed_visual_evidence():
    dims = {f"Dimension_{i}": 0 for i in range(1, 4)}
    grade = dict(s_vis=0, s_table=1, score=0.5, dims=dims, model_raw='{"Total_Score":0}')
    assert grade_issue(grade) is None
    assert grade_issue(dict(grade, model_raw="  ")) == "missing_visual_response"
    assert grade_issue(grade, finish_reason="length") == "incomplete_visual_response"
    assert grade_issue(dict(grade, dims={})) == "incomplete_visual_dimensions"
    assert grade_issue(dict(grade, score=float("nan"))) == "invalid_visual_result"
    assert grade_issue(dict(grade, error="timeout")) == "upstream_error"


def test_missing_body_preserves_diagnostics_without_exporting_a_grade(tmp_path, monkeypatch):
    case = "offline"
    folder = tmp_path / "bank/hf/DV-Evol/gold" / case
    folder.mkdir(parents=True)
    for name in ("gold.png", "gold.csv"):
        (folder / name).write_bytes(b"fixture only")
    monkeypatch.setenv(sample.ds.KEY, "offline-disabled")
    hooks = {"request": [], "response": []}
    client = SimpleNamespace(_client=SimpleNamespace(event_hooks=hooks))
    factory = SimpleNamespace(with_options=lambda **_: nullcontext(client))
    evaluator = SimpleNamespace(_make_client=lambda _: factory)
    config = SimpleNamespace(model_config={"gemini-2.5-flash": {}})

    def native_fallback(_):
        response = {"choices": [{"finish_reason": "length"}]}
        hooks["response"][0](SimpleNamespace(status_code=200, read=lambda: json.dumps(response)))
        return dict(case=case, model_raw="", dims={}, score=0.5, s_table=1, s_vis=0)

    modules = (config, evaluator, SimpleNamespace(_eval_one=native_fallback))
    with pytest.raises(ValueError, match="missing_visual_response"):
        sample.judge(tmp_path, tmp_path, tmp_path / "work", modules, case, True)
    assert not (tmp_path / "grade.json").exists()
    assert json.loads((tmp_path / "grade-invalid.json").read_bytes())["score"] is None
    assert json.loads((tmp_path / "grade-raw.json").read_bytes())["score"] == 0.5
