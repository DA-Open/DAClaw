import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest

from environments.benchmarks.harness_product.__main__ import run, score
from environments.benchmarks.harness_product.demo import CANARIES, cases
from environments.benchmarks.harness_product.inputs import Unsupported, normalize
from environments.benchmarks.harness_product.product import ProductCase, loopback_url, result_status


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def options(output, **kwargs):
    values = dict(output=output, demo=True, input=None, suite=None, data_root=None,
                  loopback_url=None, model=None, max_calls=10, max_cases=20, retries=1)
    return argparse.Namespace(**(values | kwargs))


def test_normalizer_discards_labels_and_preserves_full_allowed_context(tmp_path):
    corpus = {(suite, row.get("task_id", row.get("question_id"))): row for suite, row in cases(tmp_path)}
    raw = corpus["longmemeval", "oak-recall"]
    case = normalize("longmemeval", raw)
    assert "OAK-RIVER" in case.message() and "I noted that accession" in case.message()
    assert all(value not in case.message() for value in (*CANARIES, "has_answer", "answer_session_ids"))
    with pytest.raises(Unsupported, match="complete reference-text"):
        normalize("longmemeval", raw | {"haystack_sessions": [[{"role": "user", "content": "x" * 7950}]]})
    dacomp = corpus["dacomp-da", "seats-direct"]
    with pytest.raises(ValueError, match="basename"):
        normalize("dacomp-da", dacomp | {"files": ["../private.csv"]}, tmp_path)
    with pytest.raises(Unsupported, match="sqlite"):
        normalize("dacomp-da", corpus["dacomp-da", "sqlite-original"], tmp_path)


def test_demo_run_keeps_scope_workflow_and_failed_denominators(tmp_path):
    out = tmp_path / "run"
    asyncio.run(run(options(out)))
    summary = load(out / "summary.json")
    assert summary["denominator"] == 8
    assert summary["statuses"] == {"delivered": 5, "failed": 2, "unsupported": 1}
    assert summary["tool_refusals"] == 1
    assert summary["model_score"] is None and summary["cost_usd"] is None
    by_id = {item["id"]: item for item in summary["cases"]}
    assert by_id["sqlite-original"]["adapter_calls"] == 0
    assert by_id["unavailable-source"]["tool_refusals"] == 1
    assert by_id["unavailable-source"]["status"] == "failed"
    assert by_id["wrong-citation"]["report"] is None
    assert any(check["id"] == "report_numbers" and check["status"] == "failed"
               for verdict in by_id["wrong-citation"]["tasks"][0]["verification"] for check in verdict["checks"])
    flow = by_id["seats-workflow"]
    assert flow["link"]["phase"] == "succeeded"
    assert [item["stage"] for item in flow["tasks"]] == ["transform", "analysis"]
    assert all(task["verification"][0]["status"] == "passed" for task in flow["tasks"])
    assert [(task["requested_capability"], task["effective_capability"]) for task in flow["tasks"]] == [
        ("data_transform@1", "data_transform@1"), ("data_analysis@5", "data_analysis@4")]
    assert by_id["oak-retry"]["link"]["retry_count"] == 1
    assert [task["status"] for task in by_id["oak-retry"]["tasks"]] == ["failed", "succeeded"]
    assert all(not call["blocked_fixture_label"]
               for item in summary["cases"] for call in item.get("model_inputs", ()))
    hypotheses = [json.loads(row) for row in (out / "hypotheses.jsonl").read_text().splitlines()]
    assert all(set(item) == {"question_id", "hypothesis"} for item in hypotheses)
    assert hypotheses[0]["hypothesis"] == "OAK-RIVER"
    assert "does not establish" in hypotheses[-1]["hypothesis"]
    key = tmp_path / "oracle.json"
    key.write_text(json.dumps({"seats-workflow": {"status": "delivered", "contains": "there are 9"}}))
    grade = tmp_path / "grade.json"
    score(argparse.Namespace(run=out, key=key, output=grade))
    assert load(grade)["denominator"] == 8
    assert load(grade)["matching_contract_expectations"] == 1


@pytest.mark.parametrize("url", [
    "https://provider.invalid/v1", "http://localhost:1234/v1", "http://127.0.0.1/v1",
    "http://secret@127.0.0.1:1234/v1", "http://127.0.0.1:1234/v1?key=example",
])
def test_optional_model_endpoint_rejects_non_numeric_or_credentialed_targets(url):
    with pytest.raises(ValueError):
        loopback_url(url)


def test_loopback_sdk_uses_unlabelled_actual_model_messages(tmp_path):
    seen = []

    class Completion(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            completion = {"id": "p5-chat-fixture", "object": "chat.completion", "created": 0,
                          "model": "local-fixture", "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "OAK-RIVER"}, "finish_reason": "stop"}
            ]}
            encoded = json.dumps(completion).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Completion)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw = next(row for suite, row in cases(tmp_path) if suite == "longmemeval")
        source = tmp_path / "input.json"
        source.write_text(json.dumps([raw]))
        out = tmp_path / "run"
        asyncio.run(run(options(out, demo=False, input=source, suite="longmemeval",
                                loopback_url=f"http://127.0.0.1:{server.server_port}/v1", model="local-fixture")))
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    report = load(out / "summary.json")["cases"][0]
    assert report["hypothesis"] == "OAK-RIVER" and report["cost_usd"] is None
    [(route, request)] = seen
    assert route == "/v1/chat/completions"
    actual_user = "\n".join(message["content"] for message in request["messages"] if message["role"] == "user")
    assert "OAK-RIVER" in actual_user and raw["question"] in actual_user
    assert all(label not in json.dumps(request) for label in (*CANARIES, "has_answer", "answer_session_ids"))


def test_terminal_failure_keeps_earlier_tool_refusal_separate():
    for error in ("verification_failed", "budget_exhausted", "model_error"):
        task = {"status": "failed", "error": {"code": error}}
        assert result_status({"tasks": [task], "tool_refusals": 1}) == "failed"
    assert result_status({
        "tasks": [{"status": "failed", "error": {"code": "forbidden"}}], "tool_refusals": 0,
    }) == "refused"
    assert result_status({"tasks": [{"status": "cancelled"}], "tool_refusals": 1}) == "cancelled"
    assert result_status({"tasks": [], "runner_http_status": 403, "tool_refusals": 0}) == "refused"


@pytest.mark.parametrize("status", [200, 403])
def test_truncated_hypothesis_uses_only_full_authorized_resource(tmp_path, status):
    endpoint = "/conversations/c1"
    reply_id = "msg_1:assistant"
    task_id = "task_1"
    result_ref = "art_1"
    published = f"{endpoint}/messages/{reply_id}/artifacts/{result_ref}/view"
    long_reply = "春" * 6000 + "结论在尾部"
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == endpoint + "/messages":
            return httpx.Response(200, json={"items": [
                {"id": reply_id, "kind": "assistant", "status": "succeeded", "task_id": task_id,
                 "text": "春" * 5461, "preview_truncated": True, "full_text_url": published},
            ]})
        assert request.url.path == published
        return httpx.Response(status, text=long_reply)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://test") as api:
            runner = ProductCase(SimpleNamespace(suite="longmemeval", transform=""), api,
                                 SimpleNamespace(worker=lambda: None), None, tmp_path, fixture=False)
            runner.tasks.append({"id": task_id, "status": "succeeded", "result_ref": result_ref,
                                 "verification": [{"status": "passed", "result_ref": result_ref}]})
            if status == 403:
                with pytest.raises(httpx.HTTPStatusError):
                    await runner.deliver(endpoint, {"reply_id": reply_id})
            else:
                _, _, value = await runner.deliver(endpoint, {"reply_id": reply_id})
                assert value == long_reply

    asyncio.run(exercise())
    assert paths == [endpoint + "/messages", published]


def test_oracle_qualifies_duplicate_case_ids_by_suite(tmp_path):
    run = tmp_path / "summary.json"
    run.write_text(json.dumps({"cases": [
        {"id": "overlap", "suite": "dacomp-da", "status": "unsupported"},
        {"id": "overlap", "suite": "longmemeval", "status": "delivered", "hypothesis": "exact"},
    ]}), encoding="utf-8")
    key = tmp_path / "key.json"
    result = tmp_path / "grade.json"
    key.write_text('{"overlap":{"status":"unsupported"}}', encoding="utf-8")
    with pytest.raises(ValueError, match="ambiguous unqualified oracle ID"):
        score(argparse.Namespace(run=tmp_path, key=key, output=result))
    assert not result.exists()
    key.write_text(json.dumps({"dacomp-da/overlap": {"status": "unsupported"},
                               "longmemeval/overlap": {"status": "delivered", "contains": "exact"}}))
    score(argparse.Namespace(run=tmp_path, key=key, output=result))
    scores = load(result)
    assert scores["denominator"] == scores["matching_contract_expectations"] == 2
    assert [row["suite"] for row in scores["outcomes"]] == ["dacomp-da", "longmemeval"]
