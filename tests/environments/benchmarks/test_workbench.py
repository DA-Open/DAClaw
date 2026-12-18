"""Offline execution and artifact readback; no external accounts or model requests."""
import asyncio
import json

import pytest

from environments.benchmarks.harness_product import product, workbench, workbook


@pytest.fixture(autouse=True)
def isolated_formal_keys(monkeypatch):
    for name in ("DARA_EVAL_FORMAL_KEY_ENV", "OPENAI_OFFICIAL_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_product_and_artifact_tamper(tmp_path):
    out = tmp_path / "runs" / "real"
    summary = asyncio.run(workbench.run(tmp_path, out, ["data", "memory"]))
    assert workbench.verify(out)
    assert summary["denominator"] == 2 and summary["official_judge"] is False
    assert summary["cases"][0]["tool_actions"] > 0
    assert all(row["model_calls"] > 0 for row in summary["cases"])
    with pytest.raises(FileExistsError):
        asyncio.run(workbench.run(tmp_path, out, ["data"]))
    report = out / "data" / "report.md"
    saved = report.rename(out / "moved.md")
    assert not workbench.verify(out)
    saved.rename(report)
    (out / "data" / "report.md").write_bytes(b"changed")
    assert not workbench.verify(out)


def test_dynamic_delivery_and_missing_office(tmp_path, monkeypatch):
    monkeypatch.delenv("DARA_EVAL_SOFFICE", raising=False)
    out = tmp_path / "runs" / "schedule"
    summary = asyncio.run(workbench.run(tmp_path, out, ["events", "sheet"]))
    assert [r["status"] for r in summary["cases"]] == ["delivered", "unsupported"]
    assert summary["denominator"] == 2 and not workbench.verify(out)
    state = json.loads((out / "events/result.json").read_bytes())
    assert state["counts"] == [0, 1, 1]
    assert all(r["delivery"]["feishu"] == "not_requested" for r in state["runs"])


def test_exception_does_not_drop_cases_or_disclose_details(tmp_path, monkeypatch):
    async def fail(*args):
        raise RuntimeError("private text")

    monkeypatch.setattr(workbench, "execute", fail)
    out = tmp_path / "runs" / "failed"
    report = asyncio.run(workbench.run(tmp_path, out, ["data", "events"]))
    assert report["denominator"] == 2 and all(r["status"] == "failed" for r in report["cases"])
    assert "private text" not in (out / "summary.json").read_text(encoding="utf8")


def test_reject_unregistered_inputs_and_outside_root(tmp_path):
    for cases in [[], ["memory"] * 2, ["data", "memory", "events"], ["../data"]]:
        with pytest.raises(ValueError):
            asyncio.run(workbench.run(tmp_path, tmp_path / "runs" / "bad", cases))
    with pytest.raises(ValueError):
        asyncio.run(workbench.run(tmp_path, tmp_path / "bad", ["events"]))
    directory = tmp_path / "spreadsheet"
    directory.mkdir()
    (directory / "input.xlsx").write_bytes(b"untrusted workbook")
    (directory / "case.json").write_text(json.dumps(dict(id=workbook.SAMPLE, sha256=workbook.INPUT)))
    with pytest.raises(ValueError, match="sample changed"):
        workbook.original(tmp_path)


@pytest.mark.asyncio
async def test_explicit_formal_model_selection_without_sending(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-live-key")
    async with product.model_for(None, product.FORMAL_MODEL, 1, False, formal_gpt=True) as model:
        assert model.adapter.config.model == "gpt-6.2-sol"
        assert model.adapter.config.reasoning_effort == "low"
        assert model.adapter.config.protocol.value == "openai_responses"
        assert model.adapter.config.max_retries == 0
        assert not model.calls
    for url, name, fixture in [(None, product.FORMAL_MODEL, True), (None, "other", False),
                               ("http://localhost", product.FORMAL_MODEL, False)]:
        with pytest.raises(ValueError):
            async with product.model_for(url, name, 2, fixture, formal_gpt=True):
                pytest.fail("mixed mode was accepted")
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        async with product.model_for(None, product.FORMAL_MODEL, 2, False, formal_gpt=True):
            pytest.fail("missing key was accepted")


def test_formal_responses_wire_with_in_process_transport(tmp_path, monkeypatch):
    import httpx

    from environments.benchmarks.harness_product import __main__ as cli
    from environments.benchmarks.harness_product import demo

    calls = []
    sdk = product.AsyncOpenAI

    def handle(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, headers={"x-request-id": "req_offline_bench"}, json={
            "id": "resp_fixture", "object": "response", "created_at": 0, "status": "completed",
            "usage": {"input_tokens": 150, "output_tokens": 10, "total_tokens": 160,
                      "input_tokens_details": {"cached_tokens": 120}, "output_tokens_details": {"reasoning_tokens": 2}},
            "model": product.FORMAL_MODEL, "output": [
                {"type": "message", "role": "assistant", "id": "msg_fixture", "status": "completed",
                 "content": [{"type": "output_text", "text": "OAK-RIVER", "annotations": []}]}
            ],
        })

    def fake_sdk(**kw):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        return sdk(http_client=client, **kw)

    monkeypatch.setattr("openai.AsyncOpenAI", fake_sdk)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-example-key")
    source = tmp_path / "input.json"
    row = next(raw for suite, raw in demo.cases(tmp_path) if suite == "longmemeval")
    source.write_text(json.dumps([row]))
    out = tmp_path / "formal"
    monkeypatch.setattr("sys.argv", ["bench", "run", "--input", str(source), "--suite", "longmemeval",
                                    "--formal-gpt", "--max-cases", "1", "--output", str(out)])
    cli.main()
    (path, body), = calls
    assert path == "/v1/responses" and body["model"] == product.FORMAL_MODEL
    assert not any(label in json.dumps(body) for label in demo.CANARIES)
    result = json.loads((out / "summary.json").read_bytes())["cases"][0]
    assert result["hypothesis"] == "OAK-RIVER"
    metrics, = result["tasks"][0]["model_measurements"]
    assert metrics["native_usage_attribution"] == "terminal_attempt"
    assert metrics["native_usage"]["fields"]["input_tokens_details.cached_tokens"]["value"] == 120
    assert all(b"offline-example-key" not in f.read_bytes() for f in out.rglob("*") if f.is_file())


def test_formal_missing_key_is_not_bad_input(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import __main__ as cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    out = tmp_path / "missing"
    monkeypatch.setattr("sys.argv", ["bench", "run", "--input", "workload.json", "--suite", "longmemeval",
                                    "--formal-gpt", "--output", str(out)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert not out.exists()
