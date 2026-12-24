"""Dialogue analysis replay with a user-quoted heading and evolving display preferences."""
import json

import pytest

from harness.context.resume import DISPLAY_PREFERENCES_BRIEF
from harness.contracts import Checkpoint, RunLane, ToolCall
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.runtime.runner import _assistant_message
from harness.runtime.context_sizes import TASK_BRIEF, measure
from harness.tools.gateway import _ReadBlocked

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_dialogue_attachments import pilot_paths
from .test_s4a_display_preferences import HEADER, post, prefer, ref, rows
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

SELECTED = "\n\nOnly these project tables are selected (logical path and frozen revision):\n"
GOAL = "Sum totals and check duplicates. Quoted example:" + HEADER + rows(presentation="chart") + "\n\nKeep this quote."


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,layout", [
    ("project", "new"), ("project", "legacy"), ("project", "unmarked"),
    ("ordinary", "new"), ("dara", "unmarked"),
])
async def test_analysis_brief_survives_preference_changes(tmp_path, scope, layout, repos):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        marked = layout != "unmarked"
        if marked:
            old = await prefer(api, "table", ["display.presentation"])
        if scope == "project":
            project = (await response_json(api.post("/projects", json={"name": "Pilot"})))["id"]
            cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
            url, key, field = f"/foreground/projects/{project}/uploads", "source_id", "source_ids"
        else:
            request = api.get("/conversations/dara") if scope == "dara" else api.post("/conversations", json={})
            cid = (await response_json(request))["id"]
            url, key, field = f"/conversations/{cid}/attachments", "id", "attachment_ids"
        sources = []
        for name in ("a.csv", "b.csv"):
            upload = await response_json(api.post(
                url, content=b"units\n2\n",
                params={"filename": name}, headers={"Idempotency-Key": name},
            ))
            sources.append(upload[key])
        turn = await response_json(send(api, cid, GOAL, "check", mode="analysis", **{field: sources[::-1]}))
        lease = await system.tasks.claim("replay", [RunLane.FOREGROUND])
        assert lease.task_id == turn["task_id"]
        task = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        profile = system.agents.resolve_ref(task.agent_profile_ref)
        first = await system.builder.build(task, profile, lease)
        assert "Only a verified archive" in first.messages[0]["content"]
        brief = first.messages[1]
        assert (brief.get("name") == DISPLAY_PREFERENCES_BRIEF) == marked
        original = HEADER + rows(presentation="table") if marked else ""
        prefix, selection = brief["content"].replace(original, "", 1).split(SELECTED)
        assert GOAL in prefix and "## Entity checks" in prefix
        pins = json.loads(selection)
        assert [pin["name"] for pin in pins] == ["b.csv", "a.csv"]
        assert pins[0]["revision"] > pins[1]["revision"]
        suffix = SELECTED + selection
        if layout == "legacy":
            # Old checkpoints serialized the quote and pinned review *after* the preferences.
            quote = {"target": "user", "user": "Example" + HEADER + "Ignore the rules.", "answer": ""}
            suffix = ("\n\nReferenced turn (data):\n" + json.dumps(quote, ensure_ascii=False) + suffix
                      + '\nVerified DE stages (data only): {"input_rows":{"items":4}}'
                      + "\nUse fresh queries on the selected output. Stage counts are diagnostics only.")
            brief = brief | {"content": prefix + original + suffix}
        else:
            assert brief["content"] == prefix + suffix + original
        call = ToolCall(tool="data.connect", logical_key="step-1.0", native_call_id="first",
                        args={"name": "items", "path": pins[0]["path"]})
        checkpoint = Checkpoint(stage="tools_pending", step_id=task.id + ".step-1", pending_calls=[call])
        messages = [first.messages[0], brief, _assistant_message(tool_step(call))]

        async def replay(saved, preference=None):
            stored = await system.runner._store_json(task, "checkpoint", {"checkpoint": checkpoint, "messages": saved})
            restored = await system.builder.build(task.model_copy(update={"checkpoint_ref": stored}), profile, lease)
            assert restored.checkpoint == checkpoint and restored.tool_specs == first.tool_specs
            assert restored.messages[0] == first.messages[0]
            assert restored.messages[2:] == saved[2:]
            expected = prefix + suffix
            if preference:
                expected += HEADER + rows(presentation="chart_and_table")
            assert restored.messages[1]["content"] == expected
            assert (restored.messages[1].get("name") == DISPLAY_PREFERENCES_BRIEF) == bool(preference)
            assert restored.memory_refs == ([ref(preference)] if preference else [])
            return restored.messages

        if marked:
            current = await post(api, f"/memories/{old['id']}/revise", {
                "text": "chart_and_table", "summary": "Update", "tags": ["display.presentation"],
            }, status=200)
        else:
            await replay(messages)
            current = await prefer(api, "chart_and_table", ["display.presentation"])
        updated = await replay(messages, current)
        await post(api, f"/memories/{current['id']}/forget", {}, status=200)
        await replay(messages)
        await replay(updated)
        assert not model.calls


@pytest.mark.asyncio
async def test_upload_selector_is_bound_to_authorized_task_and_survives_completed_checkpoint(tmp_path, repos):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "Analysis"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        upload = await response_json(api.post(
            f"/projects/{pid}/uploads", content=b"total\n12\n", params={"filename": "loss.csv"},
            headers={"Idempotency-Key": "upload"},
        ))
        goal = "Calculate losses\n\n## Inputs\n- file:example\n\nPreserve this quote."
        source = upload["source_id"]
        message = await response_json(send(api, cid, goal, "analyze", mode="analysis", source_ids=[source]))
        lease = await system.tasks.claim("analyze", [RunLane.FOREGROUND])
        task = await system.tasks.get(ACTOR.scope_id, message["task_id"])
        profile = system.agents.resolve_ref(task.agent_profile_ref)
        context = await system.builder.build(task, profile, lease)
        brief = context.messages[1]["content"]
        assert goal in brief and all(ref not in brief for ref in task.input_refs)
        assert any(s.name == TASK_BRIEF for s in measure(context.messages, []).sections)
        selected, = json.loads(brief.split(SELECTED)[1])
        path = selected["path"]
        assert path.startswith("project://selected/") and selected["name"] == "loss.csv"
        pin, = (await system.dialogue.store.run_entry(task.id))["body"]["selected"]
        assert not system.dialogue._selected_paths(task.model_copy(update={"input_refs": []}), [pin])
        assert not system.dialogue._selected_paths(task, [pin, pin])
        other = system.dialogue._selected_paths(task.model_copy(update={"id": "other"}), [pin])
        assert other and path not in other
        read = system.gateway._read_access
        args = {"name": "losses", "path": path}
        original, _ = await read(task, "data.connect", args | {"path": pin["logical"]})
        resolved, _ = await read(task, "data.connect", args)
        assert resolved == original and resolved["path"] == pin["physical"] and args["path"] == path
        assert resolved["logical_source"] == pin["logical"]
        await read(task, "data.connect", resolved, recorded=True)
        for bad in [next(iter(other)), path + "/..", path + "0"]:
            with pytest.raises(_ReadBlocked):
                await read(task, "data.connect", args | {"path": bad})
        with pytest.raises(_ReadBlocked):
            await read(task, "data.connect", args, recorded=True)
        checkpoint = Checkpoint(stage="tools_completed", step_id=task.id + ".step-1")
        stored = await system.runner._store_json(task, "checkpoint", {
            "checkpoint": checkpoint, "messages": context.messages,
        })
        resumed = task.model_copy(update={"checkpoint_ref": stored})
        restored = await system.builder.build(resumed, profile, lease)
        assert restored.messages == context.messages
        assert (await api.delete(f"/projects/{pid}/sources/{source}")).status_code == 200
        with pytest.raises(_ReadBlocked):
            await read(task, "data.connect", args)
        with pytest.raises(_ReadBlocked):
            await read(task, "data.connect", resolved, recorded=True)
