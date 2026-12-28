"""AppWorld dev baseline through Dara and an isolated native AppWorld interpreter."""
import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copytree, copyfile
from tempfile import TemporaryDirectory
from uuid import uuid4

from harness.runtime.models.base import ModelError
from harness.runtime.models.openai_chat import OpenAIChatAdapter

from . import local_appworld, paper_deepseek
from .appworld_trial import bridge
from .interactive_worker import LIMITS, enable_json, native_worker as _native_worker
from .personal_common import formal_model
from .personal_live import dara_text
from .product import formal_config, write_json
from .probes.appworld_trial import APPWORLD_VERSION


# A third decision can use the case's existing allowance only after two billed, actionless cutoffs.
native_worker = partial(_native_worker, limits=LIMITS.model_copy(update={"max_model_calls": 3}))


_ADVICE = {
    "invalid_operation": (
        "No documented API was invoked. Use exactly one JSON object with app and method as separate "
        "strings and arguments as an object. Copy names from the public documentation already visible. "
        "If a signature is missing, check that specific method instead of guessing again."),
    "no_new_result": (
        "This request produced the same result before. Inspect the receipt for an error or missing "
        "parameter. Use existing evidence or change the relevant input. Never blindly repeat a write."),
    "lookup_only": (
        "So far only documentation, account access or lookups are evident. If the user requested a "
        "change, check the target and complete the authorized operation before reporting success. "
        "For a lookup, verify the answer against the requested scope without making changes."),
    "check_effect": (
        "An attempted operation is not proof of completion. Compare its receipt against the requested "
        "object and outcome. Verify an uncertain change with a direct read if time permits. "
        "Do not repeat a confirmed action or report an unresolved task as successful."),
}


class _AppProgress:
    """Advisory checks over this session's public method names and request/receipt digests."""
    def __init__(self):
        self.seen = set()
        self.lookup_only = True

    def record(self, method, request_digest, result_digest, remaining):
        if remaining <= 1:
            return []  # Leave only the submission reminder on the last call.
        flags = []
        if not method:
            flags.append("invalid_operation")
        else:
            key = (method, request_digest, result_digest)
            if key in self.seen:
                flags.append("no_new_result")
            self.seen.add(key)
            app, _, operation = method.partition(".")
            if (app != "api_docs" and operation.partition("_")[0] not in
                    ("login", "logout", "show", "list", "get", "search", "read", "find")):
                self.lookup_only = False
        if remaining <= 4:
            flags.append("lookup_only" if self.lookup_only else "check_effect")
        return flags


def _budget_message(remaining):
    if remaining == 1:
        suffix = ("Last call. Submit now with app supervisor and method complete_task. "
                  "In arguments set status to success only for a completed task, otherwise fail. "
                  "Include a concise answer only if requested. No further lookup can be followed by submission.")
    elif remaining == 2:
        suffix = ("Only one operation fits before supervisor.complete_task. Use a single or batched "
                  "authorized action or verification. Submit now if you already have the result.")
    elif remaining <= 4:
        suffix = ("Stop optional exploration. Use existing receipts, resolve only critical gaps, "
                  "and leave room to verify the result and call supervisor.complete_task.")
    else:
        suffix = "Reserve one call for supervisor.complete_task."
    return f"Remaining calls including this action: {remaining}. {suffix}"


def _saved_output(turns, count):
    fields = [((m.get("native_usage") or {}).get("fields") or {}).get("completion_tokens", {})
              for turn in turns for m in turn["model_measurements"]]
    if (len(fields) != count or any(f.get("status") != "reported" or type(f.get("value")) is not int
                                   or not 0 < f["value"] <= 4096 for f in fields)):
        raise ModelError("missing AppWorld output receipt")
    saved = 2048 * count - sum(f["value"] for f in fields)
    if saved < 0:
        raise ModelError("AppWorld output allowance exceeded")
    return saved


def _budgeted_decision(model, limit, *, paid_turns=None):
    """Account for each request made inside one simulator turn."""
    start = len(model.calls)
    saved = _saved_output(paid_turns, start) if paid_turns is not None else 0
    decide = dara_text(model, json_retry=True, action_only=True, max_output_tokens=4096 if paid_turns is not None else 2048)
    provider = getattr(model, "adapter", None)
    diagnostics = isinstance(provider, OpenAIChatAdapter) and provider.config.provider == "deepseek"

    async def choose(view, *, worker_context, max_output_tokens):
        nonlocal saved
        remaining = limit - len(model.calls)
        if remaining <= 0:
            raise ModelError("AppWorld request budget exhausted")
        # Keep a full ordinary window for every future action, including submission.
        expand = (diagnostics and saved >= 2048 and remaining > 1 and
                  any(c.get("appworld_actionless") == "length" and c.get("output_limit_reached")
                      for c in model.calls))
        ceiling = 4096 if expand else 2048
        window = min(ceiling, max_output_tokens or ceiling)
        attempts = len(model.calls) - start
        if attempts:
            notice = {"budget": _budget_message(remaining), "retry": "The prior attempt produced no action."}
            if model.calls[-1].get("appworld_new_decision"):
                notice = {"budget": _budget_message(remaining),
                          "prior_decision": "No operation was issued. Decide afresh using the current evidence."}
            if attempts == 2:
                notice["prior_decision"] = (
                    "Two replies exhausted the output limit without an operation. "
                    "Use only the smallest safe next step. For a batch, use fewer rows and share common keys."
                    if remaining > 1 else "Neither reply issued an operation. Use confirmed results only.")
            view = dict(view, messages=[*view["messages"], {"role": "system", "content": json.dumps(notice)}])
        if diagnostics:
            before = provider.require_billed_json
            provider.require_billed_json = True
        try:
            return await decide(view, worker_context=worker_context, max_output_tokens=window)
        except ModelError as error:
            if attempts:
                error.retryable = False
            if not diagnostics:
                raise
            # The adapter distinguishes a billed, actionless turn from a transport failure.
            empty = error.details.get("empty_json_stop") is True
            truncated = (error.details.get("actionless_length") is True
                         or error.details.get("discarded_json_length") is True)
            if (empty == truncated or error.details.get("responded") is not True or error.status_code is not None
                    or not error.usage or error.usage.model_calls != 1 or error.usage.input_tokens <= 0
                    or not 0 < error.usage.output_tokens <= window
                    or len(model.calls) != limit - remaining + 1):
                raise
            model.calls[-1]["appworld_actionless"] = "length" if truncated else "empty_json_stop"
            if attempts and not (truncated and model.calls[-2].get("appworld_actionless") == "length"):
                raise
            if (len(model.calls) >= limit or worker_context.remaining_budget.model_calls <= 1
                    or provider.config.max_retries != 0):
                raise
            saved -= max(0, error.usage.output_tokens - 2048)
            model.calls[-1]["appworld_new_decision"] = True
            raise ModelError("new AppWorld decision within remaining calls", retryable=True,
                             usage=error.usage, responded=True) from None
        finally:
            if diagnostics:
                provider.require_billed_json = before

    return choose


def _request(raw):
    return _decode_request(raw)[0]


def _decode_request(raw):
    """Return an operation or a fixed diagnostic, never any rejected keys or values."""
    class DuplicateKey(ValueError):
        pass

    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise DuplicateKey
        return values

    try:
        value = json.loads(raw.strip().removeprefix("```json").removesuffix("```"), object_pairs_hook=unique)
    except DuplicateKey:
        return {}, "Duplicate JSON key. Keys must be unique in every object, including arguments and each row."
    except json.JSONDecodeError:
        return {}, "Invalid JSON or multiple values. Return a single complete JSON object without extra text."
    except (ValueError, RecursionError):
        return {}, "JSON nesting or number exceeds parser limits. Use a smaller object."
    if not isinstance(value, dict):
        return {}, "Expected one JSON object. Put batch rows in the top-level each array."
    fields = {"app", "method", "arguments"}
    if not fields <= value.keys():
        return {}, "Missing top-level app, method or arguments. Even a batch needs arguments, possibly an empty object."
    if value.keys() - fields - {"each", "select"}:
        return {}, "Unexpected top-level key. Use app, method, arguments and, for batches, each and optional select."
    if "select" in value and "each" not in value:
        return {}, "select requires a batch with each. Omit select for a single call."
    # The native bridge uses ASCII-escaped JSON over a bounded line reader.
    try:
        if len(json.dumps(value, allow_nan=False)) >= 65535:
            return {}, "Operation exceeds the encoded size limit. Shorten it or reduce the batch size."
    except (ValueError, RecursionError):
        return {}, "Use finite JSON numbers and bounded nesting."
    return value, None


def _public_signatures(root, request, result, shown, *, required_reads=None):
    """Index the documented parameter names once, only for methods the simulator listed."""
    if result["method"] != "api_docs.show_api_descriptions":
        return []
    app = request["arguments"].get("app_name")
    if not isinstance(app, str) or app in shown:
        return []
    try:
        listed = json.loads(result["result"])
    except ValueError:
        return []  # Error receipts are not API indexes.
    if not isinstance(listed, list):
        return []
    folder = root / "appworld/data/api_docs/standard"
    source = next((path for path in folder.glob("*.json") if path.stem == app), None)
    if source is None:
        return []
    specs = json.loads(source.read_bytes())
    lines = []
    for row in listed:
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str) or name not in specs:
            continue
        params = specs[name]["parameters"]
        if required_reads is not None and specs[name].get("method") == "GET":
            required_reads[f"{app}.{name}"] = tuple(p["name"] for p in params if p["required"])
        keys = [p["name"] + ("" if p["required"] else "?") for p in params]
        line = f"{name}({','.join(keys)})"
        if name == "login":
            line += next((" username: " + p["description"] for p in params if p["name"] == "username"), "")
        lines.append(line)
    if lines:
        shown.add(app)
    return lines


def _request_issue(request, method, required_reads, *, api_requests=None, result_text=""):
    """Explain the observed request without inferring credentials or retrying an operation."""
    if not method:
        if not request:
            return ("Use one JSON object with app, method and arguments. Keys must be unique at every level. "
                    "For a batch add each, optionally with select. No other top-level keys.")
        if not isinstance(request["app"], str) or not isinstance(request["method"], str):
            return "Both app and method must be strings."
        if not isinstance(request["arguments"], dict):
            return "arguments must be an object."
        if "each" in request:
            return "No batch operation ran. Check the method and its parameters before continuing."
        return "The app and method pair is not in the public API catalog."
    if "each" in request:
        if api_requests is not None and api_requests < len(request["each"]):
            return ("The batch stopped early. An API request can fail after earlier changes. "
                    "Check the affected objects before continuing.")
        # The native requester records an attempt before checking its response.
        if result_text.startswith("Execution failed. Traceback:\n"):
            return ("The batch returned an execution error. Request counts do not confirm completion. "
                    "Check affected objects before continuing.")
        return None
    missing = [key for key in required_reads.get(method, ()) if key not in request["arguments"]]
    if missing:
        return ("Received a single read. Required keys missing from arguments: " + ", ".join(missing) +
                ". Prior calls do not supply them. For supported batches, put top-level each beside "
                "arguments and include the unshared required keys in every row.")
    return None


def stage(source, root, task):
    """Stage just one development task. No evaluations, answers, or private solution files."""
    folder = root / "appworld"
    folder.mkdir()
    for name in ("data/base_dbs", "data/api_docs", f"data/tasks/{task}/dbs"):
        copytree(source / name, folder / name)
    for name in ("data/version.txt", "data/datasets/dev.txt", f"data/tasks/{task}/specs.json"):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source / name, path)


async def run(args, *, reuse_output=False):
    config = formal_config()
    if config.provider != "deepseek" or not 1 <= args.max_calls <= 60:
        raise ValueError("select DeepSeek and a 1..60 call budget")
    source = args.root.resolve(strict=True) / "appworld"
    if args.out.resolve().is_relative_to(args.root.resolve()):
        raise ValueError("keep the run outside the data source")
    _, pins = local_appworld._manifest()
    local_appworld._check_task(source, args.case, pins)
    local_appworld._check_tree(source, "data/base_dbs", pins)
    args.out.mkdir(parents=True, exist_ok=False)
    name = "dara-action-" + uuid4().hex
    trial = ("dev", args.case, str(args.max_calls))
    audit = dict(model=config.model, release=paper_deepseek.RELEASE, task=args.case, split="dev",
                 worker_turns=[], routes=[], completed=False, calls=[], actions=[], max_calls=args.max_calls,
                 status="interrupted", leaderboard=False)
    # WSL can briefly retain a directory handle after both subprocesses have exited.
    with TemporaryDirectory(dir=args.out, ignore_cleanup_errors=True) as temp:
        root = Path(temp).resolve()
        stage(source, root, args.case)
        try:
            async with bridge(root, "official", name, scenario=trial, scratch=root, exchange_timeout=480) as exchange:
                info = await exchange()
                if info["version"] != APPWORLD_VERSION:
                    raise ValueError("unexpected AppWorld version")
                audit.update(version=info["version"], available_methods=info["methods"])
                messages = [{"role": "system", "content": (
                    "You operate the AppWorld simulation. Return one JSON object per turn with keys app, method, "
                    'arguments. Example format: {"app":"api_docs","method":"show_app_descriptions","arguments":{}}. '
                    "Use the native API documentation via api_docs.show_app_descriptions(), "
                    "api_docs.show_api_descriptions(app_name), api_docs.show_api_doc(app_name, api_name). "
                    "Use show_api_descriptions for names and signatures in a known app. A trailing ? marks "
                    "an optional key, omit the ? in requests. Reuse documentation. Simulated credentials "
                    "are available from supervisor.show_account_passwords(). Keep access tokens app-specific. "
                    "To batch independent calls of one method, put top-level each beside arguments. "
                    "Use arguments for shared keys ({} if none) and each for 1–32 distinct nonempty objects. "
                    "Supply every other required key in every row. Optional top-level select lists fields of a returned "
                    "object per call. Exclude supervisor, documentation and login/logout from batches. A batch "
                    "can stop partway. Check receipts before continuing, never repeat a successful write. "
                    "Plan backwards from the requested outcome, including any required action and confirmation. "
                    "Use only the simulated accounts. Finish with app supervisor, method complete_task, "
                    "arguments containing answer if requested and status success or fail. "
                    "An API read or write does not submit the task. "
                    + _budget_message(args.max_calls))},
                    {"role": "user", "content": info["goal"]},
                    {"role": "user", "content": json.dumps({"supervisor": info["supervisor"]})}]
                async with formal_model(args.max_calls) as model, native_worker(
                        config.model, lambda role: None, audit["worker_turns"], audit["routes"],
                        max_output_tokens=4096 if reuse_output else None) as deliver:
                    audit["calls"] = model.calls
                    enable_json(model)
                    progress = _AppProgress()
                    shown = set()
                    required_reads = {}
                    while len(model.calls) < args.max_calls:
                        decide = _budgeted_decision(model, args.max_calls,
                                                    paid_turns=audit["worker_turns"] if reuse_output else None)
                        raw = await deliver("agent", {"messages": messages, "role": "agent"}, decide)
                        request, invalid = _decode_request(raw)
                        result = await exchange(request)
                        remaining = args.max_calls - len(model.calls)
                        result_digest = sha256(result["result"].encode()).hexdigest()
                        request_digest = sha256(json.dumps(request, sort_keys=True).encode()).digest()
                        checks = (progress.record(result["method"], request_digest, result_digest, remaining)
                                  if not result["completed"] else [])
                        signatures = (_public_signatures(root, request, result, shown, required_reads=required_reads)
                                      if remaining > 1 else [])
                        issue = invalid or _request_issue(
                            request, result["method"], required_reads, api_requests=result.get("api_requests"),
                            result_text=result["result"])
                        audit["actions"].append(dict(remaining=remaining, method=result["method"],
                                                     completed=result["completed"], result_sha256=result_digest,
                                                     request_issue=issue, api_requests=result.get("api_requests", 0),
                                                     batch_size=len(request["each"]) if isinstance(request.get("each"), list) else None,
                                                     assistant_checks=checks, public_signatures=len(signatures)))
                        feedback = {"result": result["result"]}
                        if "each" in request:
                            feedback["native_requests"] = result.get("api_requests", 0)
                        if issue and remaining > 1 and not result["completed"]:
                            feedback["request_issue"] = issue
                        if signatures:
                            feedback["public_signatures"] = signatures
                        if remaining:
                            feedback["budget"] = _budget_message(remaining)
                        if checks:
                            feedback["action_check"] = " ".join(_ADVICE[key] for key in checks)
                        messages.extend([{"role": "assistant", "content": raw},
                                         {"role": "user", "content": json.dumps(feedback, ensure_ascii=False)}])
                        if result["completed"]:
                            audit["completed"] = True
                            break
                    if not audit["completed"] and len(audit["actions"]) < args.max_calls:
                        # Transport retries used part of the allowance. Close without submitting an answer.
                        await exchange({"_end_of_budget": True})
            audit["status"] = "finished" if audit["completed"] else "budget_exhausted"
            # Only after the solver process is closed, stage the original grader.
            local_appworld.prepare(root, (args.case,))
            with local_appworld._grader_inputs(root, args.case):
                async with bridge(root, "grade", name, scenario=trial, scratch=root, exchange_timeout=480) as exchange:
                    score = local_appworld._validated_score(await exchange())
            write_json(args.out / "grade.json", dict(score, task=args.case, split="dev",
                                                     submitted=audit["completed"], leaderboard=False))
        finally:
            write_json(args.out / "audit.json", audit)
    if root.exists():
        audit["scratch_cleanup_pending"] = root.name
        write_json(args.out / "audit.json", audit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, required=True)
    args = parser.parse_args()
    os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = paper_deepseek.KEY
    asyncio.run(run(args))
