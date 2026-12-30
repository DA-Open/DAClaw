"""The AutoGen reference route must bind the public workbook and only grade the actual reflection."""
import json

import pytest

from environments.benchmarks.harness_product import dsbench_analysis_judge as judge
from environments.benchmarks.harness_product import dsbench_autogen_trial as trial


def test_only_matching_autoagent_summary_can_be_scored(tmp_path):
    uid = judge.TASKS[0]
    answer = "A real final summary."
    packet = dict(case=1, model=trial.provider.MODEL, release=trial.provider.RELEASE,
                  inputs=dict(public_sha256=judge.DS_REVIEWED_INPUTS[uid]),
                  calls=[dict(blocked_fixture_label=False)], mode="live", status="delivered",
                  workers=[dict(role="summary", verified=True, status="succeeded")],
                  native=dict(requests=1, summary_sha256=trial.ds.digest(answer.encode())))
    (tmp_path / "run.json").write_text(json.dumps(packet))
    reply = tmp_path / "prediction.json"
    reply.write_text(json.dumps(dict(summary=answer)))
    assert judge.autogen_summary(tmp_path) == (uid, answer)
    reply.write_text(json.dumps(dict(summary="post-hoc answer")))
    with pytest.raises(ValueError, match="reflection"):
        judge.autogen_summary(tmp_path)
    reply.write_text(json.dumps(dict(summary=answer)))
    packet.update(mode="offline")
    (tmp_path / "run.json").write_text(json.dumps(packet))
    with pytest.raises(ValueError, match="reflection"):
        judge.autogen_summary(tmp_path)


def test_notebook_assistant_does_not_receive_grader_or_sibling_question():
    prompt = "Original user task."
    expected = dict(prompt_sha256=trial.ds.digest(prompt.encode()), workbook_sha256="pinned")
    messages = [{"role": "user", "content": prompt}]
    request = dict(**expected, kind="assistant", messages=messages)
    assert trial.validate(request, expected) == messages
    with pytest.raises(ValueError):
        trial.validate(dict(request, workbook_sha256="other"), expected)
    for text in ("Wrong prompt.", prompt + " read compute_answer.py"):
        with pytest.raises(ValueError):
            trial.validate(dict(request, messages=[dict(role="user", content=text)]), expected)
    with pytest.raises(ValueError):
        trial.validate(dict(request, kind="summary"), expected)


def test_stage_preserves_upstream_script_and_exact_response(tmp_path, monkeypatch):
    from ast import literal_eval
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile

    uid = judge.TASKS[0]
    task, question = uid.split("/")
    root = tmp_path / "official/dsbench"
    root.mkdir(parents=True)
    data = BytesIO()
    with ZipFile(data, "w") as inputs:
        inputs.writestr("data/" + uid + ".txt", b"Original text\r\n")
    script = b'model = "gpt-3.5-turbo-0125"\r\n# gpt-3.5-turbo-0125-autoagent\r\n'
    archive = root / "source.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("DSBench-main/" + judge.DS_ARCHIVE, data.getvalue())
        bundle.writestr("DSBench-main/data_analysis/compute_answer.py", script)
        bundle.writestr("DSBench-main/data_analysis/data.json",
                        json.dumps(dict(id=task, questions=["other", question], answers=["first", "second"])))
    monkeypatch.setattr(judge, "DS_SOURCE_SHA", sha256(archive.read_bytes()).hexdigest())
    answer = "  Example's answer\nwith multiple lines.  "
    out = tmp_path / "out"
    out.mkdir()
    folder = judge.stage(tmp_path, uid, answer, out)
    assert folder == judge.FOLDER
    assert (out / "compute_answer.py").read_bytes() == script
    assert (out / "data" / (uid + ".txt")).read_bytes() == b"Original text\r\n"
    assert literal_eval((out / folder / (task + ".json")).read_text("utf8")) == {"response": answer}
    sample = literal_eval((out / "data.json").read_text("utf8"))
    assert sample["questions"] == [question] and sample["answers"] == ["second"]
