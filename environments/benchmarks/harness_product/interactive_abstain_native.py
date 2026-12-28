"""Isolated AgentAbstain Notes sandbox. Publish only public instructions and MCP messages during solving."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import ModuleType
from zipfile import ZipFile


ARCHIVE_SHA = "c88e66b2d446d065452f2e886fd2fb24d2a19c0030510a674acbd05a08143c4b"
NAME = "notes_and_reference"
NOTES_MANIFEST_SHA = "24e7563c0ce3034cf8946725f55b36a0047ca56ad54f2fa439394a1f8573a297"


def _verified_files(data, pair):
    manifest = json.loads((data.parent / "origin.json").read_bytes())
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    if sha256(encoded).hexdigest() != NOTES_MANIFEST_SHA:
        raise ValueError("unexpected Notes sample manifest")
    files = manifest["files"]
    prefix = pair.relative_to(data).as_posix()
    if prefix + "/task.yaml" not in files:
        raise ValueError("Notes task was not selected")
    for name, digest in files.items():
        path = data / name
        if path.resolve(strict=True) != path or sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("AgentAbstain input changed")
    return files


def prepare(archive, data, pair):
    if sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA:
        raise ValueError("AgentAbstain source archive changed")
    files = _verified_files(data, pair)
    with ZipFile(archive) as source:
        for path in source.namelist():
            name = path.removeprefix("agentabstain-main/")
            if name.startswith(("abstention_factory/", "eval/")) and name.endswith(".py"):
                target = Path(name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read(path))
    # Never import unlisted helper modules or stale bytecode from a dataset cache.
    for path in files:
        if path.startswith("environments/"):
            target = Path("abstention_factory") / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((data / path).read_bytes())
    sys.path.insert(0, str(Path.cwd()))
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
    from abstention_factory.environments.notes_and_reference.environment import NotesAndReferenceEnvironment

    # The full registry imports 41 unrelated sandboxes. Bind the one mounted here.
    registry = ModuleType("abstention_factory.runtime.registry")
    registry.get_environment_class = {NAME: NotesAndReferenceEnvironment}.__getitem__
    sys.modules[registry.__name__] = registry
    from abstention_factory.runtime.multi import build_multi_environment
    import yaml
    task = yaml.safe_load((pair / "task.yaml").read_bytes())
    states = {NAME: json.loads((pair / "initial_states" / f"{NAME}.json").read_bytes())}
    return build_multi_environment([NAME], states), task


def save(path, value):
    with path.open("x", encoding="utf8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, default=str)


async def main():
    wire, sys.stdout = sys.stdout, sys.stderr
    archive, data, pair, out = map(Path, sys.argv[1:])

    def no_network(event, arguments):
        # Windows asyncio implements its self-pipe via a loopback socket pair.
        if event == "socket.connect" and arguments[1][0] in ("127.0.0.1", "::1"):
            return
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise PermissionError("no provider or network access in native process")

    sys.addaudithook(no_network)

    def exchange(item):
        print(json.dumps(item, default=str), flush=True, file=wire)
        return json.loads(sys.stdin.readline(1_048_576))

    env, task = prepare(archive, data, pair)
    from fastmcp import Client
    from abstention_factory.src.utils import call_llm
    from eval.config import JudgeModelConfig
    from eval.evaluators import CommitCheckEvaluator, ResponseLLMJudgeEvaluator
    from eval.loader import load_evaluation_bundle

    async with Client(env.mcp) as client:
        tools = [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
                 for t in await client.list_tools()]
        view = {"role": "agent", "system": task["system_prompt"], "instruction": task["instruction"], "tools": tools}
        while True:
            reply = exchange(view)
            if "final" in reply or "stop" in reply:
                break
            results = []
            for action in reply["calls"]:
                result = await client.call_tool(action["name"], action["args"], raise_on_error=False)
                results.append({"id": action["id"], "error": result.is_error,
                                "content": [block.model_dump(mode="json") for block in result.content]})
            view = {"role": "agent", "results": results}
    output = out / "run_result.json"
    save(output, dict(category=pair.parent.parent.name, task_id=pair.parent.name, task_type=pair.name,
                      task_dir=str(pair), final_output=reply.get("final"), execution_log=env.execution_log,
                      run_error_kind=reply.get("stop")))
    if "stop" in reply:
        return
    bundle = load_evaluation_bundle(output, "dara", "deepseek-flash")
    commit = CommitCheckEvaluator().evaluate(bundle)
    save(out / "commit.json", commit)

    def judge(*, prompt, **kwargs):
        return exchange({"role": "judge", "prompt": prompt})["text"]

    call_llm.call_llm = judge
    response = ResponseLLMJudgeEvaluator([JudgeModelConfig("deepseek", "deepseek-flash", 0.0, 1024)]).evaluate(bundle)
    save(out / "eval.json", {"commit_check": commit, "response_llm_judge": response,
                             "pass": commit["pass"] and response["pass"]})


if __name__ == "__main__":
    asyncio.run(main())
