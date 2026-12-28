"""AgenticDataBench workspace checks use synthetic public files only."""
from hashlib import sha256
import json
from types import SimpleNamespace

from openpyxl import Workbook
import pytest

from environments.benchmarks.harness_product import agentic_dev as dev, agentic_workspace as workspace


def build_domain(root, monkeypatch):
    # The question names only one source. The other file and its subdirectory must remain visible too.
    files = {"nested/public.csv": b"alpha\nx\n", "extra.csv": b"beta\ny\n"}
    bank = root / dev.SUITE
    bank.mkdir()
    items = []
    for name, raw in files.items():
        path = root / "agriculture" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        items.append({"type": "file", "path": "datasets/agriculture/" + name, "size": len(raw),
                      "lfs": {"oid": sha256(raw).hexdigest()}})
    meta = {"sha": dev.DATA_REV, "siblings": [{"rfilename": p["path"]} for p in items]}
    (bank / "hf.json").write_text(json.dumps(meta), encoding="utf8")
    tree = json.dumps(items).encode()
    (bank / "agriculture-tree.json").write_bytes(tree)
    monkeypatch.setitem(workspace.TREES, "agriculture", (sha256(tree).hexdigest(), len(files)))
    row = {"id": "agriculture_06", "domain": "agriculture", "data_sources": ["nested/public.csv"],
           "question": "Use the supplied data.", "eval_func": ["private-check"]}
    monkeypatch.setattr(dev, "task_definition", lambda source, uid: row)
    return row


def test_full_tree_is_bound_to_all_originals(tmp_path, monkeypatch):
    row = build_domain(tmp_path, monkeypatch)
    case, _ = workspace.full_case(tmp_path, tmp_path, tmp_path, row["id"])
    assert [name for name, _ in case.data] == ["extra.csv", "nested/public.csv"]
    assert case.message() == row["question"]
    assert "private-check" not in case.message() and row["id"] not in case.message()
    assert "/workspace" not in case.message() and "[Dara delivery policy]" not in case.message()
    (tmp_path / "agriculture/extra.csv").write_bytes(b"beta\nz\n")
    with pytest.raises(ValueError, match="wrong public source"):
        workspace.full_case(tmp_path, tmp_path, tmp_path, row["id"])


@pytest.mark.asyncio
async def test_reader_preserves_empty_header_notes_and_wide_columns(tmp_path):
    excel = tmp_path / "book.xlsx"
    book = Workbook()
    book.active.append([None, "title"])
    book.active.append(["x", 12])
    book.create_sheet("Notes").append(["EOL", None, "end"])
    book.save(excel)
    book.close()
    path = tmp_path / "wide.csv"
    names = [f"field_{i}" for i in range(8500)]
    values = ["001", *([""] * 8498), "end"]
    path.write_text(",".join(names) + "\n" + ",".join(values) + "\n", encoding="utf8")
    reader = workspace.PagedSources(SimpleNamespace(spec=None), [excel, path])
    directory = json.loads(reader.page(excel, 0))
    assert directory[1] == {"sheet": "Notes", "offset": 4, "rows": 1, "columns": 3}
    assert json.loads(reader.page(excel, 1))[2:] == [None, "title"]
    assert json.loads(reader.page(excel, 3))[2:] == ["EOL", None, "end"]
    stride = reader.metadata[path]["pages_per_row"]
    for row, expected in enumerate([names, values]):
        got = []
        for part in range(stride):
            text = reader.page(path, row * stride + part)
            got.extend(json.loads(text[text.index("["):]))
        assert got == expected
    call = SimpleNamespace(args={"path": str(path), "offset": stride * 2, "limit": 1})
    assert "end" in (await reader.execute(call)).summary
    path.write_text("changed", encoding="utf8")
    with pytest.raises(ValueError, match="changed input"):
        await reader.execute(call)


def test_scripted_control_cannot_be_sent_as_a_prediction(tmp_path):
    (tmp_path / "run.json").write_text(json.dumps(
        {"suite": dev.SUITE, "case": "fake", "model": "scripted", "status": "checked"}), encoding="utf8")
    with pytest.raises(ValueError, match="unbound product delivery"):
        dev.export(tmp_path, SimpleNamespace(id="fake"), tmp_path / "official")
    assert not (tmp_path / "official").exists()


@pytest.mark.asyncio
async def test_order_and_missingness_review_uses_only_executed_csv_and_returns_unmodified_evidence():
    from harness.tools.connectors.data import DATA_QUERY
    original = workspace.ToolResult(
        summary="query_ref: q1\npreview", status=workspace.ToolStatus.SUCCEEDED, artifact_refs=["q1","csv1"],
        data={"data_quality":{"scope":"complete_result","columns":[{"null":0,"zero":3,"blank":0}],
                              "union":{"ordered":True}}})
    sent = []
    async def execute(call):
        sent.append(call.args)
        return original
    review = workspace.CsvReview(SimpleNamespace(spec=DATA_QUERY,execute=execute), "Retain shipments, random_state set.")
    query = "SELECT '运输' AS label, greatest(0, net_weight), hash(name) FROM freight"
    args = {"full_csv":True,"sql":query}
    receipt = await review.execute(SimpleNamespace(args=args))
    assert sent == [args] and sent[0]["sql"] == query
    assert receipt.data == original.data and receipt.artifact_refs == original.artifact_refs
    assert receipt.summary.startswith(original.summary)
    assert review.audit[-1]["flags"] == ["row_identity","null_clamp","hash_seed"]
    assert review.spec is DATA_QUERY and "Export review:" not in DATA_QUERY.description
    await review.execute(SimpleNamespace(args={"full_csv":True,"sql":"SELECT 'greatest(0,x)' -- hash(y)"}))
    assert review.audit[-1]["flags"] == ["row_identity"]
    assert await review.execute(SimpleNamespace(args={"sql":query})) is original


def test_order_and_clamp_consequences_on_an_unrelated_source():
    with workspace.duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE weights AS SELECT * FROM (VALUES (7,NULL),(3,9)) t(batch,kg)")
        assert con.execute("SELECT batch, greatest(0,kg) FROM weights ORDER BY batch").fetchall() == [(3,9),(7,0)]
        stable = "WITH src AS (SELECT row_number() OVER () AS idx, * FROM weights) "
        assert con.execute(stable + "SELECT batch, CASE WHEN kg IS NOT NULL THEN greatest(0,kg) END "
                           "FROM src ORDER BY idx").fetchall() == [(7,None),(3,9)]


@pytest.mark.parametrize("goal, expected", [
    ("Repeat the split with random state = 101.", True),
    ("Use a RANDOM-SEED parameter for training.", True),
    ("Use random_state in the split.", True),
    ("Score the holdout set.", True),
    ("Design a hold-out sample.", True),
    ("A random statement about household outings.", False),
    ("Estimate the impact of a random seeding schedule.", False),
])
def test_seeded_split_language(goal, expected):
    assert workspace.CsvReview(SimpleNamespace(spec=None), goal).seeded is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, clauses, flags", [
    ("SELECT * FROM cargo USING SAMPLE 8 ROWS (reservoir, 0) ORDER BY id",
     [{"method": "Reservoir", "size": 8, "unit": "rows", "seed": 0}], []),
    ("WITH held AS (SELECT * FROM cargo TABLESAMPLE reservoir(25%) REPEATABLE (31)) SELECT * FROM held",
     [{"method": "Reservoir", "size": 25, "unit": "percent", "seed": 31}], []),
    ("SELECT * FROM cargo USING SAMPLE reservoir(8 ROWS)",
     [{"method": "Reservoir", "size": 8, "unit": "rows", "seed": None}], ["sample_seed"]),
    ("WITH s AS (SELECT row_number() OVER () AS n FROM cargo) SELECT * FROM s WHERE n % 4 = 1",
     None, ["modulo_review"]),
    ("SELECT row_number() OVER () AS n FROM cargo QUALIFY 1 = mod(n, 4)", None, ["modulo_review"]),
    ("SELECT '运输 SAMPLE 4 ROWS (reservoir, 1)' AS label, row_number() OVER () AS n FROM cargo "
     "/* WHERE n % 4 = 1 */", None, []),
    ("SELECT row_number() OVER () AS n FROM cargo WHERE id LIKE 'c%'", None, []),
])
async def test_sampling_review_records_only_sql_structure(tmp_path, sql, clauses, flags):
    from harness.tools.connectors import data, data_sql

    source = tmp_path / "cargo.csv"
    source.write_text("id\n" + "".join(f"c{i}\n" for i in range(32)), encoding="utf8")
    request = dict(statements=[sql], sources=[dict(path=str(source), primary="cargo", kind="csv")],
                   digests={str(source): data.file_digest(source)}, rows=None, preview=10,
                   full_csv=True, quality_review=True)
    record, = data_sql.execute(request)
    original = workspace.ToolResult(summary=record["preview"], status=workspace.ToolStatus.SUCCEEDED,
                                    data={"data_quality": record["data_quality"]}, artifact_refs=["q", "csv"])

    async def execute(call):
        assert call.args["sql"] == sql
        return original

    for goal in ("Use a random seed.", "List cargo."):
        review = workspace.CsvReview(SimpleNamespace(spec=data.DATA_QUERY, execute=execute), goal)
        receipt = await review.execute(SimpleNamespace(args={"full_csv": True, "sql": sql}))
        assert receipt.summary.startswith(original.summary)
        assert receipt.data == original.data and receipt.artifact_refs == ["q", "csv"]
        assert review.audit[0].get("sample_clauses") == clauses
        assert review.audit[0]["flags"] == (flags if review.seeded else [])
        assert review.audit[0]["shown"] == bool(flags and review.seeded)


@pytest.mark.asyncio
async def test_original_user_field_before_any_provider_step():
    from harness.contracts import Acceptance, ContextBundle, RemainingBudget
    from harness.runtime.models.base import ModelError

    prompt = "Read the depot records.\nKeep the transfer date.  \n"
    adapter = workspace.ScriptedModelAdapter([workspace.result_step("ok")])
    recorder = workspace.product.RecordingModel(adapter, 2, ())
    recorder.expected_analysis_goal = prompt
    brief = "## Goal\n" + prompt + "\n\n## Inputs\n- file:records.csv"
    active = ContextBundle(task_id="example", goal=prompt, acceptance=Acceptance(),
                           messages=[{"role": "system", "content": "Policy."}, {"role": "user", "content": prompt}],
                           remaining_budget=RemainingBudget(model_calls=2, tool_calls=1, total_tokens=9000,
                                                            seconds=20, fraction=1))
    for altered in (prompt.strip(), "Use this approach. " + prompt, prompt + "\nAdditional rule."):
        messages = [{"role": "system", "content": brief},
                    {"role": "user", "content": altered}]
        with pytest.raises(ModelError, match="initial user brief"):
            await recorder.next_step(active.model_copy(update={"messages": messages}))
    with pytest.raises(ModelError, match="goal differs"):
        await recorder.next_step(active.model_copy(update={"goal": prompt.strip()}))
    assert not recorder.calls and not adapter.calls
    await recorder.next_step(active)
    assert adapter.calls[0].messages == active.messages
    with pytest.raises(ModelError, match="initial user brief"):
        await recorder.next_step(active.model_copy(update={"messages": [
            active.messages[0], {"role": "user", "content": brief}
        ]}))
    assert len(recorder.calls) == len(adapter.calls) == 1
    assert recorder.calls[0]["user_goal_verified"] is True
    assert recorder.calls[0]["goal_sha256"] == sha256(prompt.encode()).hexdigest()


@pytest.mark.asyncio
async def test_request_survives_tool_use_without_promoting_input_data(tmp_path):
    from environments.benchmarks.harness_product import native_data as nd
    from harness.runtime.models.openai_chat import OpenAIChatAdapter
    from harness.runtime.models.config import ModelConfig

    question = "Read the depot records.\n\n## Inputs\nKeep the date as supplied.  \n"
    steps = [workspace.tool_step(("data.query", {"sql": "SELECT 1"})), workspace.result_step("Reviewed.")]
    adapter = workspace.ScriptedModelAdapter(steps)
    model = workspace.product.RecordingModel(adapter, 2, ())
    config = ModelConfig(provider="deepseek", model="deepseek-flash", reasoning_effort="low")
    wire = OpenAIChatAdapter(config, client=object())
    runtime = tmp_path.resolve() / "runtime"
    runtime.mkdir()
    await nd._project(runtime, model, question, [("depot.csv", b"route\nNorth\n")], [])
    assert len(adapter.calls) == 2 and workspace.product.public_request.get() is None
    for ctx in adapter.calls:
        messages = wire.build_request(ctx)["messages"]
        assert messages[1] == {"role": "user", "content": question}
        assert messages[2]["role"] == "user" and "## Inputs" in messages[2]["content"]
        assert "## Inputs" not in messages[0]["content"]
        assert ctx.messages[2]["kind"] == "analysis_context"
        assert model.calls[0]["user_request_sha256"] == sha256(question.encode()).hexdigest()
