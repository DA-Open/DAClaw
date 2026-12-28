"""Offline regression cases with invented inputs and no external inference."""
from dataclasses import replace
from datetime import datetime, timedelta
import json

import httpx
import pytest
from openpyxl import load_workbook

from environments.benchmarks.harness_product import (
    document_judge, gdpval, gdpval_files, miulife, miulife_roles, paper_deepseek, personal_probes, product,
)
from environments.benchmarks.harness_product.personal_probes_inputs import Turn


def test_fixed_route_and_incompatible_overrides(monkeypatch):
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", paper_deepseek.KEY)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("DARA_EVAL_DESKTOP_RELAY", raising=False)
    model = product.formal_config()
    assert model.api_key_env == "DEEPSEEK_KEY" and model.model == "deepseek-flash"
    assert model.base_url == "https://api.deepseek.com/v1" and model.max_retries == 0
    assert str(model.protocol) == "openai_chat" and "reasoning_content" in model.echo_fields
    with pytest.raises(ValueError):
        miulife.RoleEndpoint(miulife.UPSTREAM_URL, "fixture").validate(paper_deepseek.VARIANT)
    monkeypatch.setenv("DARA_EVAL_DESKTOP_RELAY", "http://127.0.0.1:1234/v1")
    with pytest.raises(ValueError):
        product.formal_config()


@pytest.mark.parametrize("payload", [{}, {"model": "other"}, {"model": "deepseek-flash", "resolved_model": "other"}])
@pytest.mark.parametrize("provider", ["deepseek", "penguin", "openai"])
def test_mismatched_document_judge_is_charged_but_cannot_grade(tmp_path, monkeypatch, provider, payload):
    model = "deepseek-flash" if provider == "deepseek" else "gpt-6.2-sol"
    if "resolved_model" in payload:
        payload = {**payload, "model": model}
    data = {**payload, "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]}
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: httpx.Response(200, json=data))
    judge = document_judge.Judge("fixture", tmp_path, 2, model, deepseek=provider == "deepseek",
                                 penguin=provider == "penguin")
    with pytest.raises(RuntimeError):
        judge("private prompt")
    with pytest.raises(RuntimeError, match="stopped"):
        judge("second")
    assert judge.calls == 1 and judge.failed and not (tmp_path / "judge-usage.jsonl").exists()
    receipt = json.loads((tmp_path / "judge-failures.jsonl").read_bytes())["model_receipt"]
    assert receipt["requested"] == model and not receipt["matched"]


@pytest.mark.parametrize(("payload", "verified"), [
    ({"model": paper_deepseek.MODEL}, False), ({"model": paper_deepseek.RELEASE}, True),
    ({"model": paper_deepseek.MODEL, "resolved_model": paper_deepseek.RELEASE}, True),
])
def test_alias_only_does_not_prove_a_release(tmp_path, monkeypatch, payload, verified):
    data = {**payload, "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: httpx.Response(200, json=data))
    judge = document_judge.Judge("fixture", tmp_path, 1, paper_deepseek.MODEL, deepseek=True)
    assert judge("fixture") == "{}"
    receipt = json.loads((tmp_path / "judge-usage.jsonl").read_bytes())["model_receipt"]
    assert receipt["matched"] and receipt["version_verified"] is verified


@pytest.mark.parametrize("role", ["user", "judge"])
@pytest.mark.parametrize("payload", [{}, {"model": "other"}])
def test_native_role_stops_before_forwarding_wrong_model(monkeypatch, role, payload):
    original = httpx.HTTPTransport.handle_request

    def respond(self, request):
        if request.url.host == "127.0.0.1":
            return original(self, request)
        assert request.url.host == "api.deepseek.com"
        return httpx.Response(200, json={**payload, "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    budget = miulife_roles.RoleBudget(4, 2)
    endpoint = miulife_roles.RoleEndpoint(paper_deepseek.BASE, "fixture")
    with miulife_roles.native_role(endpoint, paper_deepseek.VARIANT, role, budget) as bridge:
        with httpx.Client(trust_env=False) as client:
            body = dict(model=bridge.model, messages=[], reasoning_effort="low")
            headers = {"Authorization": "Bearer " + bridge.token}
            response = client.post(bridge.url + "/chat/completions", headers=headers, json=body)
    assert response.status_code == 502 and "choices" not in response.json()
    assert budget.model_mismatch and not budget.take(role)
    assert budget.evidence()["model_calls"] == 1
    assert not budget.measurements[0]["model_receipt"]["matched"]


@pytest.mark.parametrize("legacy", [False, True])
def test_regrade_rejects_changed_reference_before_judge(tmp_path, monkeypatch, legacy):
    root = tmp_path.resolve()
    src = root / "reference_files/source.xlsx"
    src.parent.mkdir()
    src.write_bytes(gdpval_files.render(src.name, {"Sheet": [["value"], [10]]}))
    task = dict(prompt="Report.", reference_files=["reference_files/source.xlsx"])
    tasks = {"fixture": task}
    monkeypatch.setattr(gdpval, "rows", lambda *args, **kwargs: tasks)
    hashes = gdpval.source_hashes(root, task["reference_files"])
    monkeypatch.setattr(gdpval, "INPUT_PIN", gdpval.digest(json.dumps(hashes, separators=(",", ":")).encode()))
    out = root / "trial" / "solve"
    dest = out / "files"
    dest.mkdir(parents=True)
    (dest / "answer.xlsx").write_bytes(src.read_bytes())
    run = dict(task="fixture", status="submitted", files=gdpval.submission(dest), grading_evidence="workbook-v1")
    if not legacy:
        run["source_sha256"] = hashes
    (out / "run.json").write_text(json.dumps(run), encoding="utf8")
    monkeypatch.setattr(gdpval, "score", lambda task, bundle, judge, **kw: judge())
    assert gdpval.grade(root, "fixture", out, lambda: "accepted") == "accepted"

    name = "workbook-evidence.json"
    archived = out.parent / name
    expected = archived.read_bytes()
    assert "answer.xlsx" in json.loads(expected)["submitted_workbooks"]
    # A deterministic rewrite could otherwise leave identical bytes.
    archived.write_bytes(b'{"archived": true}')
    before = {f: f.read_bytes() for f in out.parent.rglob("*") if f.is_file()}
    for review in (root / "review-1", root / "review-2"):
        review.mkdir()
        assert gdpval.grade(root, "fixture", out, lambda: "accepted", evidence_dir=review) == "accepted"
        assert (review / name).read_bytes() == expected
        assert {f: f.read_bytes() for f in out.parent.rglob("*") if f.is_file()} == before
    for invalid in (out.parent, review):
        with pytest.raises(ValueError, match="evidence directory"):
            gdpval.grade(root, "fixture", out, lambda: pytest.fail("reached the judge"), evidence_dir=invalid)
    review = root / "review-3"
    review.mkdir()
    src.write_bytes(gdpval_files.render(src.name, {"Sheet": [["value"], [20]]}))
    with pytest.raises(ValueError, match="reference files changed"):
        gdpval.grade(root, "fixture", out, lambda: pytest.fail("reached the judge"), evidence_dir=review)
    assert not any(review.iterdir())


def test_structured_delivery_independent_readback(tmp_path):
    sheet = dict(rows=[["Day", "Price", "Discount"], ["2026-05-01", 2.1, "25%"], ["2026-05-02", -0.5, "0%"]],
                 formats={"B": "currency", "C": "percent"}, totals=["B"])
    dest = tmp_path / "test.xlsx"
    dest.write_bytes(gdpval_files.render(dest.name, {"Sales": sheet}))
    wb = load_workbook(dest)
    try:
        tab = wb.active
        assert tab.freeze_panes == "A2" and tab["A2"].is_date and tab["C2"].value == 0.25
        assert tab["B4"].value == 1.6 and "$" in tab["B4"].number_format
    finally:
        wb.close()
    info, = gdpval_files.workbook_evidence(dest)
    table, = info["tables"]
    assert table["ref"] == table["filter"] == "A1:C3"
    assert table["columns"]["B"]["numeric_sum"] == "1.6"
    with pytest.raises(ValueError):
        gdpval_files.render(dest.name, {"Bad": {**sheet, "totals": ["C"]}})


def test_retry_only_malformed_batch_and_preserve_remaining_budget():
    items = [{"rubric_item_id": str(i), "score": 1, "criterion": "Check"} for i in range(21)]
    task = dict(prompt="Example", rubric_json=json.dumps(items))

    class Replay:
        def __init__(self, limit):
            self.calls, self.limit, self.prompts = 0, limit, []

        def __call__(self, prompt, system):
            self.calls += 1
            self.prompts.append(prompt)
            ids = {1: ["wrong"], 2: range(20), 3: [20]}[self.calls]
            return json.dumps({"verdicts": [dict(id=str(k), satisfied=True) for k in ids]})

    enough = Replay(3)
    assert gdpval.score(task, "file", enough)["earned"] == 21
    assert enough.prompts[0] == enough.prompts[1] != enough.prompts[2]
    limited = Replay(2)
    with pytest.raises(ValueError):
        gdpval.score(task, "file", limited)
    assert limited.calls == 1


def test_topics_ignore_question_passive_views_same_day_and_optout():
    clock = datetime(2026, 5, 10)
    active = ("item", "a\nb\nEvidence type: self-authored public activity")
    passive = ("item", "a\nb\nEvidence type: passive view")
    turn = Turn("t", "Pick something.", (active, active, active, passive), clock,
                tuple(clock - timedelta(days=n) for n in [1, 1, 2, 3]),
                (("hiking", "tea"), ("tea",), ("hiking", "books"), ("books",)))
    changed = replace(turn, prompt="Tell me about books.")
    assert personal_probes._activity_index(turn) == personal_probes._activity_index(changed) == ["hiking"]
    optout = replace(turn, prompt="Do not use my saved memories.")
    assert personal_probes._grounded_turn("personamem-v3", optout) == optout
    with pytest.raises(ValueError):
        personal_probes._activity_index(replace(turn, fact_times=(clock,)))


def test_query_score_is_independent_of_gated_alignment():
    metrics = dict(pr_query_score_0_10=5, pr_primary_dim_score=6, pr_preference_alignment_score=8,
                   pr_privacy_leak_violated=0, pr_avoid_leak_violated=0, pr_stale_preference_use_violated=0)
    def check(**changes):
        return document_judge.persona_metric("chatbot_personalized_response", metrics | changes)
    assert check()["pref_align_gated_percent"] == 80
    assert check(pr_stale_preference_use_violated=1)["pref_align_gated_percent"] == 0
    assert check(response_is_substantive=0)["pref_align_gated_percent"] == 0
    assert check(pr_privacy_leak_violated=1)["value"] == 5


@pytest.mark.asyncio
async def test_batch_prevalidation_and_sequential_clock():
    seen = []
    class Sim:
        read_tools = {"app.list_things", "app.get_entry"}

        async def execute(self, actor, action, key):
            seen.append((action.name, key))
            return miulife.Observation("ok", read_verified=True)
    names = ["app.list_things", "app.get_entry", "app.set_flag"]
    reads = [dict(name=n, arguments={}) for n in names]
    with pytest.raises(miulife.InvalidSimulatorAction):
        await miulife._read_many(Sim(), None, {"calls": reads}, "k", names)
    assert not seen
    result = await miulife._read_many(Sim(), None, {"calls": reads[:2]}, "k", names)
    assert result.read_verified and seen == [(names[0], "k/0"), (names[1], "k/1")]
    index = miulife._tool_index({"app": ["  - app.get_entry（id: string；page?: number）：说明"]})
    assert miulife._compact(index, ["app"]) == "app: get_entry(id,page?)"


def test_document_missing_votes_only_use_spare_budget():
    items = [dict(rubric_item_id=f"line-{i}", score=1 if i != 2 else -2, criterion=f"test {i}") for i in range(21)]
    task = dict(prompt="Review the delivery", rubric_json=json.dumps(items))

    class Review:
        def __init__(self, limit, stray):
            self.seen = []
            self.limit = limit
            self.calls = 0
            self.stray = stray

        def __call__(self, prompt, _system):
            self.calls += 1
            keys = [v.split(" | ")[0][5:] for v in prompt.splitlines() if v.startswith("- id=")]
            self.seen.append(keys.copy())
            if self.calls == 1:
                keys[2] = self.stray
            return json.dumps({"verdicts": [{"id": name, "satisfied": True} for name in keys]})

    judge = Review(3, "unknown")
    result = gdpval.score(task, "work product", judge)
    assert judge.seen[1:] == [["line-2"], ["line-20"]]
    assert set(result["votes"]) == {item["rubric_item_id"] for item in items}
    assert result["earned"] == 18 and result["positive_total"] == 20

    for budget, stray in ((2, "unknown"), (2, "line-1"), (2, "line-20")):
        judge = Review(budget, stray)
        with pytest.raises(ValueError, match="verdicts"):
            gdpval.score(task, "work product", judge)
        assert judge.calls == 1

    for collision in ("line-1", "line-20"):
        judge = Review(3, collision)
        gdpval.score(task, "work product", judge)
        assert judge.seen[0] == judge.seen[1] and judge.seen[2] == ["line-20"]
