import json
from pathlib import Path

import pytest

from environments.benchmarks.harness_product import dacomp_official as native
from environments.benchmarks.harness_product.inputs import Case


def _trial(out: Path, report=b"Report", status="delivered"):
    case = Case(native.SUITE, "dacomp-123", "A business question", data=(("source.sqlite", b"example"),))
    fingerprint, sources = case.fingerprint()
    (out / "product").mkdir()
    (out / "product/report.md").write_bytes(report)
    native.save(out / "run.json", dict(suite=native.SUITE, case=case.id, status=status,
                sources=sources, input_sha256=fingerprint, tasks=[{"status": "succeeded", "steps": [{"type": "sample"}]}],
                trajectory=[{"tool": "data.query", "sql": "SELECT COUNT(*) FROM t", "query_ref": "query-1"}],
                model_inputs=[{"blocked_fixture_label": False}],
                report={"sha256": native.digest(out / "product/report.md")}))
    return case


def test_export_uses_real_task_trace_and_detects_tampering(tmp_path):
    case = _trial(tmp_path)
    native.export(case, tmp_path)
    folder, images = native.sealed(case, tmp_path)
    assert not images
    trajectory = folder / f"{case.id}-traj.txt"
    entries = json.loads(trajectory.read_bytes())
    assert entries[:-1] == native.read(tmp_path / "run.json")["trajectory"]
    assert entries[-1] == {"role": "assistant", "content": "Report"}
    assert "verification" not in trajectory.read_text()
    trajectory.write_text("replaced")
    with pytest.raises(ValueError, match="digest mismatch"):
        native.sealed(case, tmp_path)


@pytest.mark.parametrize("report", [
    b"![plot](../private.png)", b"![](https://example.com/fig.png)", b"![lost](missing.png)",
    b'<img src="file:///tmp/untrusted.png">', b"![bad](C:\\plot.png)",
])
def test_unbound_images_cannot_be_silently_dropped(tmp_path, report):
    case = _trial(tmp_path, report)
    with pytest.raises(ValueError, match="image|PNG"):
        native.export(case, tmp_path)


@pytest.mark.parametrize("status", ["cancelled", "failed", "refused"])
def test_non_delivery_is_not_a_score(tmp_path, status):
    case = _trial(tmp_path, status=status)
    with pytest.raises(ValueError, match="unverified"):
        native.export(case, tmp_path)
    assert not (tmp_path / "submission").exists()


def test_solver_only_note_is_bound_to_the_original_question(tmp_path):
    from dataclasses import replace
    from environments.benchmarks.harness_product.dacomp_trajectory import DELIVERY_NOTE

    case = _trial(tmp_path)
    expected = replace(case, question=case.question + "\n\n" + DELIVERY_NOTE)
    request = tmp_path / "product/solver-request.json"
    native.save(request, dict(official_question=case.question, dara_instruction=DELIVERY_NOTE,
                              submitted_text=expected.message(), solver_input_sha256=expected.fingerprint()[0]))
    record = tmp_path / "run.json"
    run = native.read(record)
    run["solver_request_sha256"] = native.digest(request)
    record.write_text(json.dumps(run))
    native.verify_run(case, tmp_path)
    request.write_text(json.dumps(dict(native.read(request), submitted_text="changed")))
    with pytest.raises(ValueError, match="solver request"):
        native.verify_run(case, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["delivery", "figure"])
async def test_original_question_matches_the_posted_text_and_seal(tmp_path, mode):
    from unittest.mock import AsyncMock, Mock
    from environments.benchmarks.harness_product.dacomp_trajectory import DACompDeliveryCase, DACompFigureCase

    case = _trial(tmp_path)
    api = Mock()
    api.post = AsyncMock()
    api.post.return_value = Mock()
    api.post.return_value.raise_for_status.return_value.json.return_value = {"task_id": "task", "reply_id": "reply"}
    cls = DACompFigureCase if mode == "figure" else DACompDeliveryCase
    runner = cls(case, api, Mock(), None, tmp_path / "product", fixture=False)
    runner.perform = AsyncMock()
    await runner.turn("/conversation", [{"id": "source"}], 0)
    api.post.assert_awaited_once()
    sent = api.post.await_args.kwargs["json"]
    assert sent == {"mode": "analysis", "text": case.question, "source_ids": ["source"]}
    request = tmp_path / "product/solver-request.json"
    record = tmp_path / "run.json"
    run = native.read(record)
    receipt = native.read(request)
    assert receipt == dict(mode=mode, official_question=case.question, submitted_text=sent["text"],
                           solver_input_sha256=run["input_sha256"])

    def verify(body):
        request.write_text(json.dumps(body))
        run["solver_request_sha256"] = native.digest(request)
        record.write_text(json.dumps(run))
        native.verify_run(case, tmp_path)

    verify(receipt)
    for key in (*receipt, "dara_instruction"):
        with pytest.raises(ValueError, match="solver request"):
            verify({**receipt, key: "changed"})
    if mode == "figure":
        run["chart_export"] = {"ref": "unverified"}
        with pytest.raises(ValueError, match="unbound chart"):
            verify(receipt)
        with pytest.raises(ValueError, match="solver request"):
            verify({**receipt, "mode": "delivery"})
        del run["chart_export"]
        report = tmp_path / "product/report.md"
        report.write_bytes(b"![chart](chart.png)")
        run["report"]["sha256"] = native.digest(report)
        with pytest.raises(ValueError, match="unbound chart"):
            verify({**receipt, "mode": "delivery"})


def test_empty_query_trajectory_cannot_reach_rubric(tmp_path):
    case = _trial(tmp_path)
    record = tmp_path / "run.json"
    record.write_text(json.dumps(dict(native.read(record), trajectory=[])))
    with pytest.raises(ValueError, match="query trajectory"):
        native.export(case, tmp_path)


_QUERY = "art_" + "a" * 32
_MARK = '<!-- da-ref: ' + json.dumps(dict(label="n", query_ref=_QUERY, column="units", row=0, period="Q1")) + ' -->'


def _publication(tmp_path, text, *, checked=True, png=None):
    from environments.benchmarks.harness_product.dacomp_trajectory import public_report

    raw = text.encode()
    case = _trial(tmp_path, raw)
    product = tmp_path / "product"
    if png:
        (product / "chart.png").write_bytes(png)
    (product / "answer.txt").write_bytes(b"Short message.")
    run = native.read(tmp_path / "run.json")
    run["link"] = dict(reply_id="reply")
    run["receipt"] = dict(id="reply", status="succeeded",
                          visible_answer=dict(sha256=native.digest(product / "answer.txt")))
    run["report"].update(ref="result", file="report.md", bytes=len(raw))
    run["trajectory"][0].update(query_ref=_QUERY, status="succeeded")
    checks = [dict(id=key, status="passed", evidence_refs=[_QUERY] if checked or key != "report_numbers" else [])
              for key in ("evidence_refs", "query_evidence", "report_numbers")]
    task = run["tasks"][0]
    task.update(result_ref="result", verification=[dict(result_ref="result", status="passed", checks=checks)])
    body, run["public_report"] = public_report(product, run, task)
    (product / "public-report.md").write_bytes(body)
    (tmp_path / "run.json").write_text(json.dumps(run))
    native.export(case, tmp_path)
    return case, run


def test_full_report_preserves_prose_ordinary_comments_units_png_and_line_endings(tmp_path):
    text = ("## Question\r\nWhat changed?\r\n## Answer\r\n<!-- note -->\r\n"
            f"**−24.7{_MARK}%** and −24.7%{_MARK}.\r\n![Evidence](chart.png)\r\n"
            "## Evidence\r\n" + _QUERY + " | " + "long_field" * 25 + "\r\n")
    png = b"\x89PNG\r\n\x1a\nimage"
    case, run = _publication(tmp_path, text, png=png)
    folder, refs = native.sealed(case, tmp_path)
    assert refs == {"chart.png"} and (folder / "chart.png").read_bytes() == png
    assert run["public_report"]["removed"] == 2
    expected = text.replace(_MARK, "")
    assert (tmp_path / "product/report.md").read_bytes() == text.encode()
    assert (tmp_path / "product/public-report.md").read_bytes() == expected.encode()
    assert (folder / f"{case.id}.md").read_bytes() == expected.encode()
    assert native.read(folder / f"{case.id}-traj.txt") == [
        *run["trajectory"], {"role": "assistant", "content": expected}]
    (tmp_path / "product/chart.png").write_bytes(png + b"changed")
    with pytest.raises(ValueError, match="image"):
        native.sealed(case, tmp_path)


@pytest.mark.parametrize("fragment", [
    "42" + _MARK[:-1], "42" + _MARK.replace("da-ref:", "da-ref:\n"),
    "42" + _MARK.replace("Q1", "<!-- nested -->"), "42" + _MARK.replace("Q1", "Q1 --> visible <!--"),
    "42" + _MARK.replace('"row": 0', '"row": 1, "row": 0'), "42" + _MARK.replace(_QUERY, "other"),
    "42" + _MARK.replace('"row": 0', '"row": true'), "42" + _MARK + ".6",
    "42" + _MARK + "7", "42" + _MARK.replace("da-ref:", "da-history:"),
    "`42" + _MARK + "`", "~~~html\n42" + _MARK + "\n~~~", "    42" + _MARK,
    "<textarea>42" + _MARK + "</textarea>", "literal " + _MARK,
    "Some answer.\n## Evidence\n42" + _MARK, "42<!-- ordinary comment -->",
])
def test_ambiguous_visible_or_unverified_content_keeps_original(tmp_path, fragment):
    text = "## Answer\n" + fragment
    case, run = _publication(tmp_path, text)
    assert run["public_report"]["removed"] == 0
    folder, _ = native.sealed(case, tmp_path)
    assert (folder / f"{case.id}.md").read_bytes() == text.encode()


def test_number_check_without_matching_query_does_not_authorize_deletion(tmp_path):
    text = "## Answer\n42" + _MARK
    case, run = _publication(tmp_path, text, checked=False)
    assert run["public_report"]["reason"] == "unbound_query"
    folder, _ = native.sealed(case, tmp_path)
    assert (folder / f"{case.id}.md").read_bytes() == text.encode()


@pytest.mark.parametrize("target", ["report.md", "answer.txt", "public-report.md", "trajectory",
                                   "submission", "public_and_submission", "check", "result", "query"])
def test_reject_cross_file_substitution_even_with_updated_receipt(tmp_path, target):
    case, run = _publication(tmp_path, "## Answer\n42" + _MARK)
    assert run["public_report"]["removed"] == 1
    folder, _ = native.sealed(case, tmp_path)
    if target.endswith(".md") or target.endswith(".txt"):
        (tmp_path / "product" / target).write_bytes(b"changed")
    elif target == "check":
        run["tasks"][0]["verification"][0]["checks"][-1]["evidence_refs"] = []
    elif target == "query":
        run["trajectory"][0]["query_ref"] = "another"
    elif target == "result":
        run["report"]["ref"] = "another"
    else:
        path = folder / f"{case.id}-traj.txt"
        entries = native.read(path)
        if target == "trajectory":
            entries[0]["sql"] = "SELECT 0"
        else:
            entries[-1]["content"] = "changed"
            (folder / f"{case.id}.md").write_bytes(b"changed")
        path.write_text(json.dumps(entries))
        if target == "public_and_submission":
            public = tmp_path / "product/public-report.md"
            public.write_bytes(b"changed")
            run["public_report"].update(sha256=native.digest(public), bytes=7)
    record = tmp_path / "run.json"
    record.write_text(json.dumps(run))
    receipt = folder.parent / f"{case.id}.receipt.json"
    receipt.write_text(json.dumps(dict(native.read(receipt), files=native.files(folder), run_sha256=native.digest(record))))
    with pytest.raises(ValueError, match="unbound|unverified|differs"):
        native.sealed(case, tmp_path)


@pytest.mark.asyncio
async def test_scripted_product_publishes_full_reader_copy_before_export(tmp_path):
    from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
    from environments.benchmarks.harness_product.product import run_case

    case = Case(native.SUITE, "dacomp-123", "Report confirmed seats for 2030-04.",
                data=(("ledger.csv", b"seats\n2\n7\n"),))
    trial = tmp_path / "solve"
    trial.mkdir()
    product = trial / "product"
    run = await run_case(case, product, max_calls=4, retries=0, url=None, model_name="fixture",
                         token_budget=100_000, case_cls=DACompCase)
    assert run["status"] == "delivered" and run["public_report"]["removed"] == 1
    original = (product / "report.md").read_bytes()
    public = (product / "public-report.md").read_bytes()
    assert b"<!-- da-ref:" in original and b"<!-- da-ref:" not in public
    assert b"## Question" in public and b"## Evidence" in public and b"9 confirmed seats" in public
    native.save(trial / "run.json", dict(run, suite=native.SUITE, case=case.id))
    native.export(case, trial)
    folder, _ = native.sealed(case, trial)
    assert public == (folder / f"{case.id}.md").read_bytes()
