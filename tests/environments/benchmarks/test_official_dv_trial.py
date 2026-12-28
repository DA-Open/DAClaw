"""Regression checks on native DV action receipts and isolation."""
from base64 import b64encode
from hashlib import sha256

import pytest

from environments.benchmarks.harness_product.official_dv_bridge import ActionClock, saved_files
from environments.benchmarks.harness_product.official_dv_trial import (
    archive_outputs, catalog, compact_observations, delivery_note, directory_ack,
    native_submission, observation, preview_review,
)


def test_invalid_assistant_turns_do_not_consume_extra_native_steps():
    clock = ActionClock()
    clock.executed("load_image", "fig.png", "", more=False)
    for _ in range(9):
        clock.rejected(more=True, empty=False)
        clock.rejected(more=False, empty=False)
    assert clock.steps == 1 and clock.stop is None
    receipt = dict(kind="invalid", steps=1, observation="missing argument")
    assert "missing argument" in observation(receipt, 1, {"name": "python"}, "")["content"]
    with pytest.raises(ValueError):
        observation(dict(receipt, kind="observation"), 1, {"name": "python"}, "")
    clock.rejected(more=False, empty=False)
    assert clock.steps == 2 and clock.stop is None
    clock.executed("python", "inspect", "", more=True)
    clock.rejected(more=False, empty=False)
    assert clock.invalid == 0
    for _ in range(9):
        clock.rejected(more=False, empty=True)
        assert clock.stop is None
    clock.rejected(more=False, empty=True)
    assert clock.stop == "empty_tool_calls" and clock.steps == 3


def test_dv_stops_on_the_fifth_identical_action_or_second_missing_database():
    clock = ActionClock()
    for command in ["first"] * 4 + ["changed"] * 4:
        clock.executed("bash", command, "result", more=False)
        assert clock.stop is None
    clock.executed("bash", "changed", "different result", more=False)
    assert clock.stop == "repeated_action"

    clock = ActionClock()
    clock.executed("local_db_sql", "query", "Database file not found", more=True)
    clock.executed("bash", "ls", "sales.sqlite", more=False)
    clock.executed("local_db_sql", "query2", "Database file not found", more=False)
    assert clock.stop is None
    clock.executed("local_db_sql", "query3", "Database file not found", more=False)
    assert clock.stop == "database_not_found"


def test_observation_requires_actual_load_and_matching_reference():
    body = b"\x89PNG\r\n\x1a\npng-data"
    reply = dict(kind="image", steps=2, path="fig.png", image=b64encode(body).decode(),
                 observations=[dict(tool="load_image",length=60000),dict(tool="python",length=200)])
    act = dict(name="load_image")
    ref = sha256(body).hexdigest()
    observed = observation(reply,0,act,ref)
    assert observed["images"][0]["data"] == reply["image"]
    for wrong in [dict(reply,steps=1), dict(reply,path="result.png"),dict(reply,steps=61)]:
        with pytest.raises(ValueError):
            observation(wrong,0,act,ref)
    with pytest.raises(ValueError):
        observation(reply,0,act,"other_reference")
    with pytest.raises(ValueError):
        observation(reply,0,dict(name="python"),ref)


def test_native_termination_and_truncation_boundaries():
    reply = dict(kind="finish", observation="Terminated.", steps=60)
    assert "Terminated." in observation(reply,59,dict(name="finish"),"hash")["content"]
    with pytest.raises(ValueError):
        observation(reply,59,dict(name="bash"),"hash")
    with pytest.raises(ValueError):
        observation(dict(reply,steps=61),60,dict(name="finish"),"hash")
    with pytest.raises(ValueError):
        observation(dict(reply,kind="observation",observation="x"*60001),59,dict(name="python"),"hash")


def test_private_or_extra_files_cannot_be_in_public_workspace():
    files=["task.md","fig.png","data_new.csv"]
    case=dict(instruction="Plot this")
    welcome = dict(kind="start", public=files, prompt="Plot this", tools=[])
    with pytest.raises(ValueError,match="public"):
        catalog(dict(welcome,public=files+["answers.json"]),case)
    with pytest.raises(ValueError,match="public"):
        catalog(dict(welcome,prompt="Plot this\nDimension_1"),case)
    with pytest.raises(ValueError,match="catalog"):
        catalog(welcome,case)


def test_dv_compression_keeps_inputs_images_actions_and_recent_observations():
    history = [{"role": "system", "content": "policy"}, {"role": "user", "content": "public task"},
               {"role": "user", "content": "reference", "images": [{"data": "original"}]}]
    for i in range(5):
        history.extend([{"role": "assistant", "content": f"python({i})"},
                        {"role": "user", "content": f"Observation (step {i+2}/60): start" + "X"*36000 + "end"}])
    history.append({"role": "user", "content": "preview", "images": [{"data": "rendered"}]})
    view = history.copy()
    assert compact_observations(view, [], 16384) > 0
    assert view[:3] == history[:3] and view[-4:] == history[-4:]
    assert all(a == b for a, b in zip(view, history) if b["role"] == "assistant")
    assert "Dara compressed" in view[4]["content"] and view[4]["content"].endswith("end")
    assert "Dara compressed" not in history[4]["content"]
    assert compact_observations(view, [], 16384) == 0


def test_advice_tracks_actual_image_steps_without_inventing_new_calls():
    assert delivery_note(48, 1, 48) is None
    assert "Stop exploring" in delivery_note(49, 1, 43)["content"]
    assert "1 model request left" in delivery_note(45, 1, 59)["content"]
    assert "8 native steps" in delivery_note(52, 6)["content"]
    assert "6 steps" in delivery_note(52, 6)["content"]
    assert "finish" in delivery_note(59, 6)["content"]
    assert delivery_note(60, 6) is None
    assert delivery_note(50, 1, 60) is None


def test_compound_cd_loses_stdout_only_on_matching_controller_receipt():
    act = dict(name="bash", args={"code": "cd /workspace && wc -l customers.csv"})
    response = {"observation": "The command to change directory to /workspace is executed successfully."}
    assert directory_ack(act, response)
    assert not directory_ack(act, {"observation": "18 customers.csv"})
    assert not directory_ack(dict(act, args={"code": "cd reports"}), response)
    assert not directory_ack(dict(act, name="python"), response)


def test_incomplete_preview_charges_only_real_steps_without_attaching_any_image():
    part = dict(kind="image_incomplete", steps=58, truncated_by_generic_step=True, remaining_pages=2,
                observations=[dict(tool="load_image",length=60000),dict(tool="python",length=54020)])
    action = dict(name="load_image")
    event = observation(part, 56, action, "")
    assert "2 native steps" in event["content"] and "images" not in event
    for invalid in [dict(part,steps=59),dict(part,image="fragment"),dict(part,remaining_pages=1)]:
        with pytest.raises(ValueError):
            observation(invalid, 56, action, "")


def test_saved_artifacts_remain_distinct_from_explicit_and_missing_submissions(tmp_path):
    root = tmp_path / "sandbox"
    root.mkdir()
    (root/"result.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    (root/"result.csv").write_bytes(b"product,sales\nA,7\n")
    (root/"secrets.txt").write_bytes(b"private")
    run = dict(status="artifacts_only", steps=60, outputs={}, history=[
        dict(action=dict(name="python"), reply=dict(steps=60,kind="observation"))])
    archive_outputs(run, tmp_path, saved_files(root), "step_limit")
    assert set(run["outputs"]) == {"result.csv","result.png"}
    assert (tmp_path/"result.csv").read_bytes() == (root/"result.csv").read_bytes()
    assert native_submission(run) and not run["explicit_finish"] and not run["native_finished"]
    assert not native_submission(dict(run, status="delivered"))
    assert not native_submission(dict(run, stop_reason="model_call_limit"))
    assert not native_submission(dict(run, steps=59))
    assert not native_submission(dict(run, outputs={"result.csv": "partial"}))


def test_review_requires_real_candidate_and_time_for_repairs():
    reply = dict(kind="image", path="result.png", image_sha256="candidate", steps=58)
    assert "Dara chart review" in preview_review(reply, "ref")
    assert not preview_review(reply, "candidate")
    assert not preview_review(dict(reply, path="fig.png"), "ref")
    assert not preview_review(dict(reply, steps=59), "ref")
    assert not preview_review({"kind": "invalid"}, "ref")


def test_unit_review_requires_requested_axis_rate_and_a_different_explicit_source():
    from environments.benchmarks.harness_product.official_dv_trial import unit_review

    def review(label="Electricity (kWh)", operation="", steps=58, calls=58, status="saved",
               task="Show energy per resident", axis="Electricity per resident", export="df.to_csv('out.csv')"):
        code = (f"field = '{label}'\nvalues = df[field]\n{operation}\n"
                f"ax.set_ylabel('{axis}')\n{export}")
        return unit_review(task, dict(name="python", args=dict(code=code)),
                           dict(kind="observation", steps=steps, observation=status), calls)

    assert "denominator" in review()
    assert review("Spending (EUR)", task="Visits per patient", axis="Visits per patient")
    assert not review("Power (kWh per resident)")
    assert not review("Electricity (kWh/person)")
    assert not review(operation="fallback = 'Cost (USD)'\nsecond = df[fallback]")
    assert not review(operation="values = values / residents")
    assert not review(operation="values = values.div(population)")
    assert not review(status="SyntaxError: missing bracket")
    assert not review(steps=59) and not review(calls=59)
    assert not review(axis="Energy per household")
    assert not review(task="Plot totals")
    assert not review(export="print(values)")
    assert not review("Unknown")


def test_unit_review_checks_title_and_a_literal_measure_without_flagging_groups():
    from environments.benchmarks.harness_product.official_dv_trial import unit_review

    def check(label="Electricity (kWh)", key="measure", extra="", axis="Index", step=52):
        code = (f'sub = df[df["{key}"] == "{label}"]\n{extra}\n'
                f'ax.set_title("Electricity per building")\nax.set_ylabel("{axis}")\n'
                'sub.to_csv("result.csv")')
        return unit_review("Report electricity per building", dict(name="python", args=dict(code=code)),
                           dict(kind="observation", steps=step, observation="saved"), 52)

    assert "per building" in check()
    assert check("Costs (EUR)", "metric_label")
    assert not check("Electricity (kWh per building)")
    assert not check("East (urban)", "region")
    assert not check(extra="sub = sub / buildings")
    assert not check(extra='other = df[df["variable"] == "Units (count)"]')
    assert not check(extra='other = (df["metric"] == "Power (W)") | (df["metric"] == "Water (L)")')
    assert not check("East (urban)", "region", extra='# df["metric"] == "Usage (kWh)"')
    assert not check(axis="Electricity per client")
    assert not check(step=59)
