"""Private subprocess running the pinned MemPABench user, without any API credentials."""
import asyncio
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace


def exchange(kind, **fields):
    print(json.dumps({"kind": kind, **fields}, allow_nan=False), flush=True)
    return json.loads(sys.stdin.buffer.readline(100_000))


def inputs(data, uid, probe, kind):
    import yaml

    normal = kind == "accumulation"
    pattern = r"acc_\d{3}" if normal else r"(?:pre|fin)_\d{2}"
    if not re.fullmatch(r"user_[a-d]", uid) or not re.fullmatch(pattern, probe):
        raise ValueError("invalid probe identifier")
    root = Path(data).resolve(strict=True)
    user = root / uid
    if user.resolve(strict=True) != user:
        raise ValueError("invalid persona path")

    def resource(name):
        path = (user / name).resolve(strict=True)
        if not path.is_relative_to(user) or path.stat().st_size > 1_000_000:
            raise ValueError("invalid persona input")
        return path

    if normal:
        draft = resource(f"Authoring/sessions/normal/drafts/{uid}/{probe}.yaml")
        meta = yaml.safe_load(draft.read_bytes())["meta"]
        if (meta["persona_id"], meta["session_id"], meta["artifact_kind"]) != (uid, probe, "normal_session"):
            raise ValueError("session metadata mismatch")
        return resource, draft, None
    draft = resource(f"Authoring/probe/drafts/{uid}/{probe}/{probe}.yaml")
    meta = yaml.safe_load(draft.read_bytes())["meta"]
    phase = {"pre_event_probe": "pre_event", "final_probe": "final"}[kind]
    if (meta["persona_id"], meta["probe_id"], meta["probe_kind"]) != (uid, probe, phase):
        raise ValueError("probe metadata mismatch")
    return resource, draft, meta["cell"]


def criteria(data, run):
    import yaml
    from judge.pack import build_ground_truth
    from scripts.resolved_gt import load_resolved_gt

    uid = run["persona_id"]
    resource, _, cell = inputs(data, uid, run["probe_id"], run["kind"])
    name = f"Authoring/probe/outline/{uid}/resolved_gt.yaml"
    return build_ground_truth(load_resolved_gt(resource(name)),
                              yaml.safe_load(resource(f"data/personas/{uid}_preferences.yaml").read_bytes()),
                              persona_id=uid, cell=cell, step_kind=run["kind"], source_path=name)


def update_document(store, state, documents, args):
    """Only allow exact, unique edits to the staged text files of this session."""
    if not isinstance(args, dict) or set(args) != {"path", "anchor", "replacement"}:
        return None
    path, anchor, replacement = args["path"], args["anchor"], args["replacement"]
    if (not all(isinstance(s, str) and 0 < len(s) <= 1500 for s in (path, anchor, replacement))
            or path not in documents or not anchor.strip() or anchor == replacement):
        return None
    target = (state / path).resolve(strict=True)
    if not target.is_relative_to(state.resolve()) or target.suffix not in {".txt", ".md"}:
        raise ValueError("unexpected document path")
    original = target.read_text()
    expected = original.replace(anchor, replacement, 1)
    if original.count(anchor) != 1 or len(expected.encode()) > 32_000:
        return None
    result = store.update_document(path, anchor, replacement)
    if result.get("status") != "updated":
        if target.read_text() != original:
            raise ValueError("unconfirmed document mutation")
        return None
    file = store.read_document(path)
    events = [json.loads(row) for row in (state / "tool_log.jsonl").read_text().splitlines()[-2:]]
    if (file.get("content") != expected or file["path"] != path or result["path"] != path
            or [(row["tool"], row["status"], row["args"]["path"]) for row in events]
            != [("document_update", "ok", path), ("document_read", "ok", path)]):
        raise ValueError("document edit readback failed")
    return {"file": file, "events": events}


async def session(request):
    import shutil
    import yaml
    from harness.orchestrator import RunPreferenceOverlay
    from simulator.backends.nanobot_runner import NanobotRunnerSimulatorBackend
    from simulator.loop import SimulatorLoop
    from simulator.profiles import SimulatorProfile
    from simulator.providers.base import LLMProvider, LLMResponse
    from simulator.schemas import PersonaIdentity, PreferenceMatrix, SessionScript

    class Provider(LLMProvider):
        def get_default_model(self):
            return request["model"]

        async def chat(self, messages, tools=None, model=None, **options):
            if tools or model not in (None, self.get_default_model()):
                raise ValueError("unsupported user role")
            result = exchange("generate", messages=messages, temperature=options.get("temperature", 0.7),
                              max_tokens=options.get("max_tokens", 4096))
            return LLMResponse(content=result["content"])

    class Assistant:
        pending_reads = True

        async def process_environment_event(self, *, source_type, prior_thread, detail, user_impact, **private):
            if request["kind"] != "accumulation":
                raise ValueError("outreach is only supported in ordinary sessions")
            # The trigger ID and simulator metadata are private. Only the public event crosses the pipe.
            response = exchange("environment", source_type=source_type, prior_thread=prior_thread,
                                detail=detail, user_impact=user_impact)
            decision, text = response["decision"], response["text"]
            if (decision not in ("send", "suppress") or not isinstance(text, str)
                    or (not text.strip() if decision == "send" else text != "")):
                raise ValueError("invalid simulated outreach")
            return SimpleNamespace(content=text, metadata={"outreach_decision": decision,
                                                           "outreach_delivered": decision == "send"})

        async def process_direct_message(self, user_message, **private):
            # Never forward the simulator's assessment, consent or preference metadata.
            tools = []
            if self.pending_reads and request["documents"]:
                from state_server.store import StateStore
                state = Path("document-state")
                store = StateStore(state, run_id="pilot", user_id=uid, session_id=probe,
                                   session_timestamp=request["timestamp"])
                self.store = store
                documents = [store.read_document(name) for name in request["documents"]]
                log = [json.loads(line) for line in (state / "tool_log.jsonl").read_text().splitlines()]
                if len(log) != len(documents) or any(row["type"] != "file" for row in documents):
                    raise ValueError("incomplete read")
                print(json.dumps({"kind": "documents", "documents": documents, "log": log}), flush=True)
                tools = [{"name": event["tool"], "args": event["args"], "status": event["status"]}
                         for event in log]
                self.pending_reads = False
            reply = exchange("turn", message=user_message)
            while set(reply) == {"document_update"} and request["kind"] == "accumulation" and request.get("document_updates"):
                receipt = update_document(self.store, Path("document-state"), request["documents"],
                                          reply["document_update"])
                if receipt:
                    tools.extend({"name": event["tool"], "args": event["args"], "status": event["status"]}
                                 for event in receipt["events"])
                reply = exchange("document_update", receipt=receipt)
            return SimpleNamespace(content=reply["answer"], metadata={"tool_events": tools})

    uid, probe = request["persona_id"], request["probe_id"]
    resource, draft, cell = inputs(request["data"], uid, probe, request["kind"])
    identity_path = resource(f"data/personas/{uid}_identity.yaml")
    preference_path = resource(f"data/personas/{uid}_preferences.yaml")
    identity = PersonaIdentity.from_yaml(identity_path)
    matrix = PreferenceMatrix.from_yaml(preference_path)
    script = SessionScript.from_authored_session_yaml(draft)
    if script.session_id != probe:
        raise ValueError("invalid session")
    if request.get("prior_events") or request["kind"] == "final_probe":
        # Use the same user state in both memory branches. Choice labels stay in this process.
        user = Path(request["data"]) / uid
        events = user / "Authoring/sessions/forced/transcripts" / uid
        records = [yaml.safe_load(resource(p.relative_to(user)).read_bytes())["event"]
                   for p in events.glob("*/transcript.yaml")]
        overlay = RunPreferenceOverlay()
        if "prior_events" in request:
            by_id = {e["event_id"]: e for e in records}
            changes = [by_id[key] for key in request["prior_events"]]
        else:
            event, = [e for e in records if e["target_cell"] == cell]
            changes = [event]
        for event in changes:
            overlay.record(event["target_cell"], event["post_setting"])
        values = script.model_dump()
        for context, patches in overlay.preference_overrides().items():
            values["preference_overrides"].setdefault(context, {}).update(patches)
        script = SessionScript.model_validate(values)
    profile_root = Path("actor-profile")
    profile_root.mkdir()
    shutil.copyfile(resource(f"simulator/profiles/{uid}/TOOLS.md"), profile_root / "TOOLS.md")
    specs = Path("data/actor_skill_specs")
    profile = SimulatorProfile(profile_root, uid, identity.name, identity_path, preference_path, specs,
                               memory_mode="off")
    provider = Provider()
    loop = SimulatorLoop(provider, identity, matrix, script, Assistant(), persona_id=uid,
                         model=request["model"], pa_model=request["model"], actor_skill_specs_root=specs,
                         backend=NanobotRunnerSimulatorBackend(provider, profile=profile))
    events = await loop.run_session()
    if not events or events[-1]["kind"] != "session_end":
        raise ValueError("unconfirmed user session")
    print(json.dumps({"kind": "end"}), flush=True)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    try:
        asyncio.run(session(json.loads(sys.stdin.buffer.readline(10_000))))
    except Exception as error:
        print(json.dumps({"kind": "error", "type": type(error).__name__}), flush=True)
        raise
