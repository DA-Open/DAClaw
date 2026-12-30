import asyncio
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import re
from threading import Thread
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from environments.benchmarks.harness_product import dabstep_live as live, native_data, product


CANARY = "evaluator-only-dabstep-canary"


def _bank(tmp_path):
    root = tmp_path / "official" / "dabstep"
    context = root / live.CONTEXT
    context.mkdir(parents=True)
    (root / "hf.json").write_text(json.dumps({"sha": live.REVISIONS["dabstep"]}), encoding="utf-8")
    dev = root / live.DEV
    dev.parent.mkdir(parents=True)
    rows = [{"task_id": 999, "question": "How many units were processed?", "guidelines": "Return one number.",
             "answer": "8", "evaluator_note": CANARY}]
    dev.write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
    payloads = {"payments.csv": b"units,identifier,description\n3,001,\n5,002,example\n",
                "acquirer_countries.csv": b"code\nNL\n", "merchant_category_codes.csv": b"mcc\n0123\n",
                "fees.json": b'[{"ID":1,"type":["a"],"amount":null},{"ID":2,"type":[],"new":7}]',
                "merchant_data.json": b'[{"merchant":"demo","acquirer":["demo"]}]', "manual.md": b"Heading\n\nBody\n",
                "payments-readme.md": b"Field guide\n"}
    for name, body in payloads.items():
        (context / name).write_bytes(body)
        receipt = {"sha256": sha256(body).hexdigest(), "size": len(body)}
        (context / (name + ".receipt.json")).write_text(json.dumps(receipt), encoding="utf-8")
    return root


def test_staged_context_preserves_identifiers_nested_values_and_lines(tmp_path):
    root = _bank(tmp_path)
    files, provenance = live._data_files(root)
    data = dict(files)
    payments = pq.read_table(BytesIO(data["payments.parquet"]))
    assert payments.to_pylist() == [{"units": "3", "identifier": "001", "description": ""},
                                   {"units": "5", "identifier": "002", "description": "example"}]
    fees = pq.read_table(BytesIO(data["fees.parquet"]))
    assert fees.to_pylist() == [{"ID": 1, "type": ["a"], "amount": None, "new": None},
                                {"ID": 2, "type": [], "amount": None, "new": 7}]
    manual = pq.read_table(BytesIO(data["manual.parquet"]))
    assert manual.to_pydict() == {"line_number": [1, 2, 3], "text": ["Heading", "", "Body"]}
    assert len(data) == len(provenance) == len(live.SOURCES)
    assert all(CANARY.encode() not in body for body in data.values())
    task, = live._select(root, ["999"])
    message = live._message(task)
    assert message == "How many units were processed?\n\nReturn one number."
    pair = SimpleNamespace(text="  Daily sales?\n", format=" Keep two decimals.\r\n")
    assert live._message(pair) == "  Daily sales?\n\n\n Keep two decimals.\r\n"
    assert CANARY not in message
    with pytest.raises(ValueError, match="distinct task IDs"):
        live._select(root, ["999", "999"])
    (root / live.CONTEXT / "fees.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="source receipt"):
        live._data_files(root)


def test_indexed_csv_retains_header_first_row_and_lexical_codes(tmp_path):
    root = _bank(tmp_path)
    folder = root / live.CONTEXT
    raw = b'\xef\xbb\xbf,code,detail\n0,0021,"A,B"\n1,0042,\n'
    (folder / "merchant_category_codes.csv").write_bytes(raw)
    (folder / "merchant_category_codes.csv.receipt.json").write_text(
        json.dumps({"sha256": sha256(raw).hexdigest(), "size": len(raw)}))
    files, _ = live._data_files(root)
    lookup = pq.read_table(BytesIO(dict(files)["merchant_category_codes.parquet"]))
    assert lookup.to_pydict() == {"source_index": ["0", "1"], "code": ["0021", "0042"], "detail": ["A,B", ""]}
    with pytest.raises(ValueError, match="ambiguous"):
        live._payments(b",source_index,title\n2,3,name\n")


def test_guide_fragments_are_readable_in_the_actual_query_preview():
    from harness.tools.connectors.data import _cell
    rows = ["", "文" * live.PREVIEW_WIDTH, "|" * live.PREVIEW_WIDTH,
            "Hourly quotas | Service categories | A cap applies only to the published window. " * 3]
    table = live._document(("\n".join(rows) + "\n").encode())
    assert table["text"].to_pylist() == rows
    assert table["line_number"].to_pylist() == list(range(1, len(rows) + 1))
    for line, row in zip(rows, table.to_pylist(), strict=True):
        parts = [row[name] for name in table.column_names if name.startswith("part_")]
        assert "".join(parts) == line
        assert "".join(_cell(value) for value in parts) == line.replace("|", "\\|")


def test_native_formal_routes_through_shared_adapter_without_reading_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DARA_EVAL_FORMAL_KEY_ENV", raising=False)
    calls = []
    cfg = object()

    class Adapter:
        @property
        def _client(self):
            return self

        async def close(self):
            calls.append("close")

    adapter = Adapter()
    monkeypatch.setattr(product, "formal_config", lambda: cfg)

    def create_adapter(config):
        assert config is cfg
        calls.append("create")
        return adapter

    async def fake_project(runtime, model, prompt, files, binding):
        assert runtime.is_dir() and model.adapter is adapter and not binding
        assert prompt == "Public question" and files == [("data.csv", b"x\n1\n")]
        calls.append("project")
        return {"verified": True}

    monkeypatch.setattr(product, "create_adapter", create_adapter)
    monkeypatch.setattr(native_data, "_project", fake_project)
    args = SimpleNamespace(command="solve", output=tmp_path, model_url=None, model=product.FORMAL_MODEL,
                           formal_gpt=True)
    result = asyncio.run(native_data._execute(args, None, SimpleNamespace(prompt="Public question"),
                                              [("data.csv", b"x\n1\n")]))
    assert result["verified"] and calls == ["create", "project", "close"]
    assert native_data.model_path(args) == "product_formal_gpt"


def test_dabstep_normal_api_uses_model_tools_then_scores_in_evaluator(tmp_path, monkeypatch):
    bank = _bank(tmp_path)
    output = tmp_path / "run"
    seen = []

    def decide(request):
        tools = [entry["function"]["name"] for entry in request["tools"]]
        messages = request["messages"]
        tools_seen = [message["content"] for message in messages if message["role"] == "tool"]
        if not tools_seen:
            source_brief = next(m["content"] for m in messages if "Only these project tables" in m["content"])
            sources, _ = json.JSONDecoder().raw_decode(source_brief.split("frozen revision):\n", 1)[1])
            path = next(row["path"] for row in sources if row["name"] == "payments.parquet")
            return "data.connect", {"path": path, "name": "payments"}, tools
        if len(tools_seen) == 1:
            return "data.query", {"sql": "SELECT 'all' AS period, SUM(CAST(units AS BIGINT)) AS answer FROM payments"}, tools
        query, = re.findall(r"^query_ref: (\S+)$", tools_seen[1], re.MULTILINE)
        if len(tools_seen) == 2:
            scalar, = re.findall(r"^\| all \| (\d+) \|$", tools_seen[1], re.MULTILINE)
            citation = {"label": "units", "query_ref": query, "column": "answer", "row": 0, "period": "all"}
            return "artifacts.write", {"name": "analysis", "media_type": "text/markdown",
                                       "content": f"## Answer\n{scalar}<!-- da-ref: {json.dumps(citation)} -->"}, tools
        artifact, = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tools_seen[2])
        return "submit_result", {"summary": "Analysis complete.", "artifacts": {"analysis": artifact},
                                 "evidence": [query], "time_intent": "recompute"}, tools

    class Completion(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, request))
            tool, args, allowed = decide(request)
            name, = [choice for choice in allowed if choice in (tool, tool.replace(".", "__"), tool.replace(".", "_"))]
            call = {"id": f"call_{len(seen)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            response = {"id": "mock-response", "object": "chat.completion", "created": 0, "model": "test",
                        "choices": [{"index": 0, "finish_reason": "tool_calls",
                                     "message": {"role": "assistant", "content": None, "tool_calls": [call]}}]}
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    async def judge(script, scorer, gold, predictions, target, *ids):
        assert Path(script).name == "extended_data_grader.py" and Path(scorer) == bank / live._DAB_SCORER
        assert Path(gold) == bank / live.DEV and ids == ("999",) and len(seen) == 4
        assert json.loads(Path(predictions).read_bytes()) == {"task_id": "999", "agent_answer": "8"}
        Path(target).write_text(json.dumps({"split": "public-dev", "correct": 1, "selected": 1}), encoding="utf-8")

    monkeypatch.setattr(live, "_independent_judge", judge)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Completion)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        args = SimpleNamespace(command="solve", data=tmp_path, output=output, task=["999"], model="test",
                               model_url=f"http://127.0.0.1:{server.server_port}/v1", formal_gpt=False)
        result = asyncio.run(live._run(args))
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert result["status"] == "scored" and result["product_verified_and_queried"] == 1
    assert result["benchmark_aggregate"] is False and result["model_calls"] == 4
    assert {path for path, _ in seen} == {"/v1/chat/completions"}
    assert CANARY not in json.dumps(seen) and "agent_answer" not in json.dumps(seen)

def test_managed_deepseek_checks_route_and_records_real_model(monkeypatch):
    from argparse import ArgumentParser
    from environments.benchmarks.harness_product import paper_deepseek
    parser = ArgumentParser()
    native_data.add_model_arguments(parser)
    monkeypatch.delenv("DARA_EVAL_FORMAL_KEY_ENV", raising=False)
    with pytest.raises(SystemExit):
        native_data.resolve_model_arguments(parser, parser.parse_args(["--deepseek"]))
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", paper_deepseek.KEY)
    args = parser.parse_args(["--deepseek"])
    native_data.resolve_model_arguments(parser, args)
    assert args.formal_gpt and args.model == product.selected_model() == paper_deepseek.MODEL
    assert native_data.model_path(args) == "product_deepseek"


def test_official_dev_rejects_missing_or_changed_upload(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_data
    root = _bank(tmp_path)
    # Rectangular JSON source, like the pinned public corpus.
    folder = root / live.CONTEXT
    guide = b"Resources and public documentation | " * 7 + b"\n"
    (folder / "manual.md").write_bytes(guide)
    (folder / "manual.md.receipt.json").write_text(
        json.dumps({"sha256": sha256(guide).hexdigest(), "size": len(guide)}))
    body = b'[{"ID":1,"type":["a"],"amount":null}]'
    (folder / "fees.json").write_bytes(body)
    (folder / "fees.json.receipt.json").write_text(json.dumps({"sha256": sha256(body).hexdigest(), "size": len(body)}))
    monkeypatch.setitem(batch_data._PINS, "dabstep", {live.DEV.as_posix(): sha256((root / live.DEV).read_bytes()).hexdigest()})
    monkeypatch.setattr(live, "SOURCE_SHA256", {k: sha256((folder / k).read_bytes()).hexdigest() for k in live.SOURCES})
    files, _ = live._data_files(root)
    assert len(live._check_public_dev(root, files)) == 7
    tampered = files.copy()
    index = live.SOURCES.index("manual.md")
    name, body = tampered[index]
    table = pq.read_table(BytesIO(body))
    tampered[index] = name, live._parquet(table.set_column(2, "part_1", [[CANARY]]))
    with pytest.raises(ValueError, match="changed content"):
        live._check_public_dev(root, tampered)
    with pytest.raises(ValueError, match="incomplete"):
        live._check_public_dev(root, files[:-1])
    files[0] = files[0][0], live._parquet(live._payments(b"units,identifier,description\n3,1,\n5,002,example\n"))
    with pytest.raises(ValueError, match="changed content"):
        live._check_public_dev(root, files)
    (root / live.DEV).write_text("{}")
    with pytest.raises(ValueError, match="approved snapshot"):
        live._check_public_dev(root, files)
