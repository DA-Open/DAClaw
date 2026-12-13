"""Real dialogue and Worker inputs for contextual confirmed preference selection."""
from datetime import timedelta
import json

import pytest

from harness.contracts import StaleLease, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def _preference(api, summary, text, **settings):
    return await response_json(api.post("/memories", json={
        "kind": "preference", "summary": summary, "text": text, **settings,
    }))


async def _chat(api, *, project_id=None):
    body = {"title": "Synthetic task"}
    if project_id is not None:
        body["project_id"] = project_id
    return (await response_json(api.post("/conversations", json=body)))["id"]


def _refs(context):
    return [row["ref"] for row in context_part(context)["preferences"]]


def _ref(record):
    return f"memory:{record['id']}@{record['version']}"


async def _ask(system, model, api, question, key, *, project_id=None, reply="Synthetic reply"):
    cid = await _chat(api, project_id=project_id)
    model._script.append(result_step(reply))
    accepted = await response_json(send(api, cid, question, key))
    assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
    context = model.calls[-1]
    assert context.task_id == accepted["task_id"] and question in context.messages[1]["content"]
    messages = (await page(api, cid))["items"]
    assert any(item["id"] == accepted["reply_id"] and item["text"] == reply for item in messages)
    return context


async def test_selects_relevant_bilingual_preferences_without_irrelevant_pins(repos, tmp_path):
    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, peer, _):
        weekly = await _preference(api, "周报结构", "周报用进展、风险、下一步三节。", pinned=True)
        clock.advance(timedelta(days=45).total_seconds())
        coffee = await _preference(api, "coffee tasting guide", "Use aroma, acidity, and aftertaste for coffee tasting.")
        recent = await _preference(api, "周报结构", "周报新增一段里程碑。")
        for index in range(14):
            clock.advance(1)
            await _preference(api, f"合成陈列档案 {index}", "按架位整理展示架。")
        equipment = await _preference(api, "显微成像材料", "合成样本只贴蓝标签。")
        await _preference(api, "自行车零件", "维修自行车先拍照片。", pinned=True)
        language = await _preference(api, "通用语言", "请用中文回答。", pinned=True)
        await _preference(api, "报告详略", "brief", tags=["display.detail"])

        cn = "请写一份本周周报。本周进行数据检查，下周继续试用。"
        english = "Prepare a coffee tasting note for these samples."
        zh_context = await _ask(system, model, api, cn, "p4-chinese")
        en_context = await _ask(system, model, api, english, "p4-english")
        both = await _ask(system, model, api, "请写周报，并整理 coffee tasting note。", "p4-two-topics")
        project = (await response_json(api.post("/projects", json={"name": "合成项目"})))["id"]
        for project_id in (None, project):
            scoped = await _ask(system, model, api, "请给周报准备一份材料。", f"p4-overlap-{project_id}",
                                project_id=project_id)
            expected = {_ref(weekly), _ref(recent), *([_ref(language)] if project_id is None else [])}
            assert {row["ref"] for row in context_part(scoped)["preferences"]
                    if row["semantics"]["scope"] == "conversation"} == expected
            assert _ref(equipment) not in _refs(scoped)
        zh_refs = _refs(zh_context)
        assert zh_refs.index(_ref(recent)) < zh_refs.index(_ref(weekly))
        assert _ref(weekly) not in _refs(en_context) and _ref(coffee) in _refs(en_context)
        assert _ref(language) in _refs(en_context)
        assert {_ref(weekly), _ref(coffee)} <= set(_refs(both))
        assert "维修自行车" not in str(both.messages)
        dims = context_part(zh_context, manifest=True)["preferences"]
        assert [pref["value"] for pref in dims if pref.get("scope") == "reports_only"] == ["brief"]
        rows = context_part(zh_context)["preferences"]
        ordinary = [row for row in rows if row["semantics"]["scope"] != "reports_only"]
        assert len(ordinary) <= 4 and sum(len(row["text"]) for row in ordinary) <= 1600

        exception = "请写周报，这一次只要一段，不使用小节。"
        temporary = await _ask(system, model, api, exception, "p4-exception", reply="这一份合成周报使用单段。")
        assert "Only the current task brief expresses the user's current intent." in temporary.messages[0]["content"]
        current = (await response_json(api.get(f"/memories/{weekly['id']}")))["record"]
        assert current["version"] == weekly["version"] and current["status"] == "confirmed"
        amended = await response_json(api.post(f"/memories/{weekly['id']}/revise", json={
            "summary": "周报结构", "text": "周报改成成果和下周计划两节。", "tags": ["pinned"],
        }))
        assert amended["status"] == "confirmed"
        corrected = await _ask(system, model, api, cn, "p4-revised")
        assert _ref(amended) in _refs(corrected) and _ref(weekly) not in _refs(corrected)
        assert _refs(await _ask(system, model, peer, cn, "p4-other-owner")) == []
        await response_json(api.patch("/me", json={"use_memory": False}))
        assert _refs(await _ask(system, model, api, cn, "p4-disabled")) == []


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
async def test_prefs_keep_tool_scope_and_resume_only_authorized_versions(repos, tmp_path, monkeypatch, project, revoke):
    clock = Clock()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project_id = None
        if project:
            project_id = (await response_json(api.post("/projects", json={"name": "Synthetic workspace"})))["id"]
        cid = await _chat(api, project_id=project_id)
        unrelated = await _preference(api, "自行车维护", "维修自行车先拍照片。", pinned=True)
        record = await _preference(api, "出差方案约束", "仅在出差方案经过审核后使用合成配置。" * 65)
        question = "请起草出差方案。"

        def before(context):
            rows = context_part(context)["preferences"]
            assert _refs(context) == [_ref(record)] and _ref(unrelated) not in _refs(context)
            assert rows[0]["requires_original"] and not rows[0]["text"]
            names = {tool.name for tool in context.tool_specs}
            if project:
                assert "ask the user to restate the constraint" in context.messages[0]["content"]
                assert not any(name.startswith(("dialogue.", "memory.")) for name in names)
            else:
                assert "dialogue.read_preference" in names
            # Project chat must refuse this tool. Ordinary chat can read the
            # selected reference and makes a genuine durable read receipt.
            return tool_step(("dialogue.read_preference", {"ref": _ref(record)}))

        model._script.extend([before, result_step("请在本次会话明确给出出差约束。")])
        accepted = await response_json(send(api, cid, question, "p4-project-resume"))
        task_id = accepted["task_id"]
        save = repos.tasks.checkpoint
        saved = []

        async def interrupt(lease, ref, now):
            await save(lease, ref, now)
            shot = json.loads((await system.artifacts.read(ref, ACTOR)).content)
            if shot["checkpoint"]["stage"] == "tools_completed":
                saved.append(shot)
                raise StaleLease("interrupt after the project tool receipt")

        with monkeypatch.context() as injection:
            injection.setattr(repos.tasks, "checkpoint", interrupt)
            assert (await system.worker(worker_id="p4-first").run_once()).lease_lost
        first_context, = model.calls
        assert len(saved) == 1
        original_actions = await repos.actions.list_for_task(task_id)
        assert len(original_actions) == (0 if project else 1)
        assert (await peer.get(f"/conversations/{cid}/messages")).status_code == 404
        if revoke:
            await response_json(api.post(f"/memories/{record['id']}/forget"))
        else:
            # A stronger candidate arrives after the original task started.
            await _preference(api, "出差方案", "出差方案只记录白天班次。", pinned=True)
        clock.advance(61)
        assert await repos.tasks.reclaim_expired(clock(), 3) == 1
        outcome = await system.worker(worker_id="p4-resumed").run_once()
        assert outcome.committed and await repos.actions.list_for_task(task_id) == original_actions
        if revoke:
            assert outcome.status is TaskStatus.FAILED and len(model.calls) == 1
            return
        assert outcome.status is TaskStatus.SUCCEEDED
        final_context = model.calls[-1]
        assert final_context.messages[:len(first_context.messages)] == first_context.messages
        assert _refs(final_context) == [_ref(record)] and "白天班次" not in str(final_context.messages)


async def test_project_chat_keeps_authorized_topic_history_without_crossing_projects(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=Clock())
    async with system.lifespan(), clients(system) as (api, peer, _):
        first_project, second_project = [
            (await response_json(api.post("/projects", json={"name": name})))["id"]
            for name in ("合成项目甲", "合成项目乙")
        ]
        thread = await _chat(api, project_id=first_project)
        separate = await _chat(api, project_id=second_project)
        topic = await _preference(api, "钨粉验收", "钨粉验收给出物料号和保管组。", pinned=True)
        display = await _preference(api, "报告详略", "brief", tags=["display.detail"])
        sent_marker = "首轮合成独有标记 TX-81"

        async def turn(cid, text, key, reply):
            model._script.append(result_step(reply))
            receipt = await response_json(send(api, cid, text, key))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            return receipt, model.calls[-1]

        first, initial = await turn(thread, "钨粉验收需要记录哪些内容？", "project-pref-first", sent_marker)
        assert _refs(initial) == [_ref(topic)]
        assert _ref(display) not in initial.memory_refs
        repeat, recalled = await turn(thread, "上一轮的合成标记是什么？", "project-pref-next", "已核对上轮问答。")
        assert any(row["assistant"] == sent_marker for row in context_part(recalled)["recent_turns"])
        assert _ref(topic) in recalled.memory_refs and _ref(display) not in recalled.memory_refs
        assert not any(tool.name.startswith(("dialogue.", "memory.")) for tool in recalled.tool_specs)

        _, isolated = await turn(separate, "上一轮的合成标记是什么？", "project-pref-separate", "此项目没有上轮标记。")
        assert sent_marker not in str(isolated.messages)
        assert (await peer.get(f"/conversations/{thread}/messages")).status_code == 404
        move = await api.put(f"/conversations/{thread}/project", json={"project_id": second_project})
        assert move.status_code == 409

        await response_json(api.patch("/me", json={"use_memory": False}))
        _, disabled = await turn(thread, "还记得上一轮吗？", "project-pref-off", "记忆停用。")
        assert sent_marker not in str(disabled.messages) and _ref(topic) not in disabled.memory_refs
        await response_json(api.patch("/me", json={"use_memory": True}))
        _, reenabled = await turn(thread, "上一轮的合成标记是什么？", "project-pref-on", "重新核对。")
        assert any(row["assistant"] == sent_marker for row in context_part(reenabled)["recent_turns"])
        await response_json(api.post(f"/memories/{topic['id']}/forget"))
        _, revoked = await turn(thread, "说一下早先的合成标记。", "project-pref-forgotten", "原资料已撤回。")
        assert sent_marker not in str(revoked.messages) and _ref(topic) not in revoked.memory_refs
        messages = {row["id"]: row for row in (await page(api, thread))["items"]}
        for receipt in (first, repeat):
            assert messages[receipt["reply_id"]]["status"] == "unavailable"


async def test_unrelated_project_chat_is_not_bound_to_report_preferences(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=Clock())
    async with system.lifespan(), clients(system) as (api, _, _):
        project = (await response_json(api.post("/projects", json={"name": "合成一号项目"})))["id"]
        target = (await response_json(api.post("/projects", json={"name": "合成二号项目"})))["id"]
        cid = await _chat(api, project_id=project)
        display = await _preference(api, "报告详略", "brief", tags=["display.detail"])
        result = await response_json(send(api, cid, "你好，今天过得怎样？", "project-small-talk"))
        message = "你好，这是一条无关报告的合成闲聊。"
        model._script.append(result_step(message))
        advance = model.next_step

        async def forget_display_during_model(context, **kwargs):
            assert _ref(display) not in context.memory_refs
            assert "reports_only" not in str(context.messages)
            candidate = await advance(context, **kwargs)
            await response_json(api.post(f"/memories/{display['id']}/forget"))
            return candidate

        monkeypatch.setattr(model, "next_step", forget_display_during_model)
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert any(row["id"] == result["reply_id"] and row.get("text") == message for row in (await page(api, cid))["items"])
        moved = await response_json(api.put(f"/conversations/{cid}/project", json={"project_id": target}))
        assert moved["project_id"] == target
