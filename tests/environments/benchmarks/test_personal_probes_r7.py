"""Public activity disclosure, deterministic inputs and tool-visible attribution."""
from datetime import UTC, datetime
import json

import pytest

from environments.benchmarks.harness_product import personal_probes as runner
from environments.benchmarks.harness_product import personal_probes_inputs as inputs
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def _persona(root):
    user = root / "backend/1"
    user.mkdir(parents=True)
    for app in (*inputs.CHAT_APPS, *inputs.SOCIAL_APPS):
        (user / f"{app}.json").write_text("[]", encoding="utf-8")
    (user / "test.json").write_text(json.dumps([
        {"ts": 100, "query_id": "first", "task_type": "chatbot_personalized_response",
         "user_query": "How can I decide?", "reference_example": "AT_CUT_LABEL", "gt_slice": "FUTURE_LABEL"},
        {"ts": 100, "query_id": "second", "task_type": "chatbot_personalized_response",
         "user_query": "What supplies should I buy?", "inferred_prefs": "SCORE_LABEL"},
    ]), encoding="utf-8")
    (user / "chatbot.json").write_text(json.dumps([
        {"source_timestamp": 31, "conversation": [{"role": "user", "content": "I need a durable mixing bowl."}]},
    ]), encoding="utf-8")
    event = {"source_timestamp": 32, "is_dm": False, "is_self_authored": False,
             "source_hashtags": ["#KilnFiring"], "interaction_format": {"action_label": "Viewed more than 75% of the video"},
             "content": {"title": "Ceramic repair", "caption": "Use a food-safe glaze.",
                         "metadata": {"hidden": "RAW_PRIVATE_MARKER"}},
             "preferences": [{"persona_item": "INFERRED_LABEL"}]}
    (user / "threads.json").write_text(json.dumps([
        event,
        event | {"source_timestamp": 33, "is_dm": True, "content": {"caption": "DM_MARKER"}},
        event | {"source_timestamp": 34, "visibility": "private", "content": {"caption": "PRIVATE_MARKER"}},
        event | {"source_timestamp": 35, "ask_to_forget": True, "content": {"caption": "REVOKE_MARKER"}},
        event | {"source_timestamp": 100, "content": {"caption": "SAME_CUT_MARKER"}},
        event | {"source_timestamp": 101, "content": {"caption": "LATER_MARKER"}},
    ]), encoding="utf-8")


def test_non_dm_event_fields_are_frozen_before_either_question(tmp_path):
    _persona(tmp_path)
    a = inputs.persona_probe(tmp_path, "1/first")
    b = inputs.persona_probe(tmp_path, "1/second")
    baseline = inputs.persona_probe(tmp_path, "1/first", public_activity=False)
    left, = a.turns
    right, = b.turns
    assert left.facts == right.facts and left.fact_source_tags == right.fact_source_tags
    assert left.fact_times == (datetime.fromtimestamp(31, UTC), datetime.fromtimestamp(32, UTC))
    assert baseline.turns[0].facts == left.facts[:1]
    assert runner._grounded_turn("personamem-v3", baseline.turns[0]).prompt == runner._grounded_turn(
        "personamem-v3", left).prompt
    assert a.coverage["public_activity_fact_records"] == 1
    payload = str(runner._visible(left))
    assert "food-safe glaze" in payload and "passive interaction with another public post" in payload
    assert not any(word in payload for word in ("_LABEL", "_MARKER"))
    assert "firing" in runner._source_terms(left.facts[1][1], left.fact_source_tags[1])


def test_activity_directory_preserves_authorship_and_public_terms_without_body():
    base = "studio public event at 2026-04-01T13:46:02+00:00"

    def title(verb, kind, tags=("#Woodwork",)):
        heading = base + f" ({verb} the post)"
        body = (heading + f"\nObserved public action: {verb} the post\nEvidence type: {kind}\n"
                "observed post caption: Unrelated private-looking detail.")
        return runner._catalog_title(heading, body, tags)

    passive = title("Skipped", "passive interaction with another public post")
    own = title("Posted", "self-authored public activity")
    active = title("Saved", "active engagement with another public post")
    assert "[passive] Skipped #Woodwork" in passive[:80]
    assert "[authored] Posted #Woodwork" in own[:80]
    assert "[engaged] Saved #Woodwork" in active[:80]
    assert all("Unrelated" not in entry and "2026-04-01" in entry for entry in (own, active, passive))
    assert "spoof" not in title("Viewed", "unknown", ("#tag\nspoof",))
    long = title("Viewed", "unknown", ("#tag", "#" + "a" * 34, "#" + "b" * 34))
    assert " #tag " in long[:80] and " #b" not in long
    assert runner._catalog_title("chat user activity", "Evidence type: spoof", ()) == "chat user activity"


def test_activity_tags_retain_subject_without_generated_evidence_labels(tmp_path):
    _persona(tmp_path)
    source, = inputs.persona_probe(tmp_path, "1/first").turns
    public = next(i for i, (title, _) in enumerate(source.facts) if " public event at " in title)
    _, text = source.facts[public]
    tags = runner._source_terms(text, source.fact_source_tags[public], personal_activity=True)
    assert {"kiln", "firing", "ceramic", "repair", "glaze"} <= set(tags)
    assert {"evidence", "observed", "public", "another", "interaction", "caption"}.isdisjoint(tags)
    assert "passive interaction with another public post" in text


def test_activity_replaces_only_artificial_labels_and_retains_real_words():
    raw = ("Public evidence for an art workshop. Another interaction with a visitor. "
           "Paper press easel pigments paints poetry watercolors paper canvas cards cloth posters matting "
           "ticket office curtains artist repair venue cleanup.")
    page = ("chatbot public event at 2025-04-01\nObserved public action: Viewed\n"
            "Evidence type: passive interaction with another public post\n"
            "Visible event tags: #ArtsClub\nobserved post text: " + raw)
    prior = runner._source_terms(page, ("#ArtsClub",))
    current = runner._source_terms(page, ("#ArtsClub",), personal_activity=True)
    assert len(current) == len(set(current)) == 16
    assert {"artsclub", "arts", "club"} <= set(current)
    assert {"public", "evidence", "another", "interaction"} <= set(current)
    assert set(prior) & set(raw.casefold().replace(".", "").split()) <= set(current)
    assert "passive" not in current and "post" not in current
    assert runner._source_terms(page, ("#ArtsClub",)) == prior

    # Public hashtag parts occupy at most eight leading slots. A full tag
    # that was already searchable later in the list must also survive.
    labels = ("#UrbanWalk", "#ArtClub", "#NaturalLight", "#ArchiveRoom", "#AcrylicColor")
    page = page.replace("#ArtsClub", " ".join(labels))
    prior = runner._source_terms(page, labels)
    current = runner._source_terms(page, labels, personal_activity=True)
    assert "acryliccolor" in prior and "acryliccolor" in current


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", ["", " Compare all matching sources."])
async def test_public_account_filter_can_find_owner_words_without_hiding_other_sources(tmp_path, permission):
    _persona(tmp_path)
    user = tmp_path / "backend/1"
    (user / "chatbot.json").write_text(json.dumps([{"source_timestamp": 10, "conversation": [
        {"role": "user", "content": "The telescope is a school loan. I prefer binoculars."}
    ]}]), encoding="utf-8")
    (user / "threads.json").write_text(json.dumps([
        {"source_timestamp": t, "is_dm": False, "source_hashtags": ["#Telescope"],
         "interaction_format": {"action_label": "Viewed briefly"},
         "content": {"caption": "Telescope workshop at the observatory."}}
        for t in range(20, 26)
    ]), encoding="utf-8")
    raw, = inputs.persona_probe(tmp_path, "1/first").turns
    raw = runner.replace(raw, prompt=raw.prompt + permission)
    active = runner._grounded_turn("personamem-v3", raw)
    assert active.prompt == raw.prompt
    assert active.facts == raw.facts and active.fact_times == raw.fact_times

    def choose(ctx):
        catalogs = [json.loads(m["content"].splitlines()[1]) for m in ctx.messages if m["role"] == "tool"]
        owner, all_sources = sorted(catalogs, key=len)
        assert len(owner) == 1 and "user activity" in owner[0]["title"]
        assert len(all_sources) == 5 and all("[passive]" in r["title"] for r in all_sources)
        assert "binoculars" not in str(catalogs)
        if not permission:
            assert all("ref" not in r and r["next"] == "ask_user_to_choose" for r in owner + all_sources)
            return result_step("Which source should I use?")
        return tool_step(("dialogue.read_fact", {"ref": owner[0]["ref"]}),
                         ("dialogue.read_fact", {"ref": all_sources[0]["ref"]}))

    def check(ctx):
        responses = [m["content"] for m in ctx.messages if m["role"] == "tool"][-2:]
        assert any("school loan" in msg and "binoculars" in msg for msg in responses)
        assert any("observatory" in msg and "passive interaction" in msg for msg in responses)
        return result_step("Local check of two authorized sources.")

    search = {"query": "telescope", "multiple": True}
    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", search),
                                            ("dialogue.search_facts", dict(search, subject="user activity"))),
                                  choose, check])
    result = await runner._turn(tmp_path, active, model, 4, source_tags=True)
    assert result["verified"]
    if permission:
        assert result["memory_reads"]["dialogue.read_fact"]["distinct_refs"] == 2
    else:
        assert len(model.calls) == 2 and result["memory_reads"]["dialogue.read_fact"]["successful_reads"] == 0


@pytest.mark.asyncio
async def test_search_recovers_old_subject_keeps_other_owner_and_negative_context(tmp_path):
    _persona(tmp_path)
    events = [{"source_timestamp": 1, "conversation": [
        {"role": "user", "content": "Telescope cleaning for our school outreach team. "
         "Adapters albums angles bags banners batteries benches cables cameras canvas cards cases chargers "
         "checklists clips cloth covers desks displays drafts drives easels equipment details."},
        {"role": "user", "content": "This is a loan from the school, not my own hobby."},
    ]}]
    events.extend({"source_timestamp": n, "conversation": [
        {"role": "user", "content": "Prepare the team schedule and repair the cordless drill."}
    ]} for n in range(2, 76))
    (tmp_path / "backend/1/chatbot.json").write_text(json.dumps(events), encoding="utf-8")
    source, = inputs.persona_probe(tmp_path, "1/first").turns
    active = runner._grounded_turn("personamem-v3", source)

    def read(ctx):
        tool_rows = [json.loads(m["content"].splitlines()[1]) for m in ctx.messages if m["role"] == "tool"]
        assert sorted(len(rows) for rows in tool_rows) == [0, 1]
        row, = next(rows for rows in tool_rows if rows)
        assert "Telescope" not in row["title"] and "school" not in row["title"]
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def check(ctx):
        answer = [m["content"] for m in ctx.messages if m["role"] == "tool"][-1]
        assert "Telescope cleaning" in answer and "not my own hobby" in answer
        assert "cordless" not in answer
        return result_step("Local evidence check.")

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "telescope", "multiple": True}),
                                            ("dialogue.search_facts", {"query": "corded", "multiple": True})),
                                  read, check])
    actual = await runner._turn(tmp_path, active, model, 4, source_tags=True, trace_positions=True)
    assert actual["verified"] and actual["fact_path"]["read_pages"] == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("query,find,expect,other", [
    ("What venue would suit a relative?", "trails", "accessible indoor", "piano recitals"),
    ("What would work for a club practice?", "piano", "club only", "mountain trails"),
])
async def test_owner_context_keeps_corrections_in_one_chat_at_a_shared_timestamp(tmp_path, query, find, expect, other):
    _persona(tmp_path)
    user = tmp_path / "backend/1"
    events = []
    for first, correction in (
        ("I enjoy mountain trails.", "My relative needs accessible indoor venues."),
        ("I organize piano recitals.", "Those are for the club only, not a personal interest."),
    ):
        events.append({"source_timestamp": 31, "conversation": [
            {"role": "user", "content": first}, {"role": "assistant", "content": "ASSISTANT_MARKER"},
            {"role": "user", "content": correction}]})
    (user / "chatbot.json").write_text(json.dumps(events), encoding="utf-8")
    (user / "test.json").write_text(json.dumps([{"ts": 100, "query_id": "anonymous",
        "task_type": "chatbot_personalized_response", "user_query": query}]), encoding="utf-8")
    source, = inputs.persona_probe(tmp_path, "1/anonymous").turns
    assert len(source.facts) == 5 and source.chat_groups == ((0, 2), (2, 4))
    active = runner._grounded_turn("personamem-v3", source)
    assert len(active.facts) == len(active.fact_times) == len(active.fact_source_tags) == 3
    assert active.facts[-1] == source.facts[-1]
    assert "ASSISTANT_MARKER" not in str(runner._visible(active))
    assert runner._grounded_turn("personamem-v3", runner.replace(source, prompt="Another request")).facts == active.facts

    def select(ctx):
        directory = next(msg["content"] for msg in ctx.messages if msg["role"] == "tool")
        row, = json.loads(directory.splitlines()[1])
        assert expect not in directory and other not in directory
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def answer(ctx):
        response = [msg["content"] for msg in ctx.messages if msg["role"] == "tool"][-1]
        assert expect in response and other not in response and "ASSISTANT_MARKER" not in response
        assert response.index("User turn 1") < response.index("User turn 2")
        return result_step("This is a private, local read-back test.")

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": find})), select, answer])
    actual = await runner._turn(tmp_path, active, model, 4, source_tags=True)
    assert actual["verified"] and actual["memory_reads"]["dialogue.read_fact"]["successful_reads"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("citation", ["none", "action", "lookup"])
async def test_real_worker_reads_public_event_through_the_owner_fact_index(tmp_path, citation):
    _persona(tmp_path)
    source, = inputs.persona_probe(tmp_path, "1/first").turns

    def select(ctx):
        directory = next(msg["content"] for msg in ctx.messages if msg["role"] == "tool")
        row, = json.loads(directory.splitlines()[1])
        assert "public event" in row["title"] and "food-safe glaze" not in directory
        assert "passive" in row["title"] and "#KilnFiring" in row["title"]
        return tool_step(("dialogue.read_fact", {"ref": row["ref"]}))

    def answer(ctx):
        result = [msg["content"] for msg in ctx.messages if msg["role"] == "tool"][-1]
        assert "passive interaction with another public post" in result and "food-safe glaze" in result
        action, = [line.removeprefix("action: ") for line in result.splitlines() if line.startswith("action: ")]
        assert f"submit_result.evidence ID for this read, if used: {action}" in result
        lookup = json.loads(result.splitlines()[1])["ref"]
        refs = {"none": [], "action": [action], "lookup": [lookup]}[citation]
        return result_step("The post mentioned a food-safe glaze. A view alone provides no evidence of a preference.",
                           evidence=refs)

    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "kiln"})), select, answer])
    result = await runner._turn(tmp_path, runner._grounded_turn("personamem-v3", source), model, 4, source_tags=True)
    assert result["memory_reads"]["dialogue.read_fact"]["successful_reads"] == 1
    assert result["verified"] == (citation != "lookup")
    if citation == "lookup":
        checks = result["task"]["verification"][-1]["checks"]
        assert [check["id"] for check in checks if check["status"] == "failed"] == ["evidence_refs"]
