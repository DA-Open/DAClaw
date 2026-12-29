"""Controller for the separate Harbor process. Standard input carries data, never host commands."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import sys


def observation(data):
    # SWE-agent/config/spreadsheet.yaml keeps the first and last 5,000
    # characters. Never shorten the original task, or alter older messages.
    text = json.dumps(data, ensure_ascii=False)
    if len(text) > 10_000:
        text = (text[:5000] + f"\n[Long observation: {len(text)-10_000} characters elided. "
                "Use a smaller range or a targeted command for omitted details.]\n" + text[-5000:])
    return "Observation from sandbox:\n" + text


def retry_reservation(adapter):
    """Apply only to this trial's provider. Ordinary calls still request 2,048."""
    config = getattr(adapter, "config", None)
    if config is not None and config.provider == "deepseek":
        adapter.config = replace(config, max_output_tokens=8192)
        adapter.max_output_tokens = adapter.config.max_output_tokens
    return adapter.max_output_tokens


def review_reminder(remaining):
    if remaining == 1:
        return ("Dara final request: only submit with an empty argument object may run. "
                "Submit only if you have already saved and checked the workbook. Otherwise stop without submitting.\n")
    if not 1 < remaining <= 5:
        return ""
    return ("Dara review reminder: verify the saved output against the original and the task. "
            "Prioritize unfinished edits or repairs and keep a separate request for submit.\n")


def workbook_review(action, result, remaining, scripts=None):
    """Give one review cue on apparent workbook writes, without claiming a file exists."""
    if (remaining < 3 or not action or action.name != "bash" or result.get("exit_code") != 0):
        return ""
    command = action.args.get("command")
    if not isinstance(command, str) or not command.strip():
        return ""
    writes = any(op in command for op in (".save(", ".to_excel(", "ExcelWriter("))
    # A shell here-document can stage a writer many turns before Python runs it.
    # Track only explicit paths from this trial. Never read a script on the host.
    lines = command.strip().splitlines()
    try:
        parser = shlex.shlex(lines[0], posix=True, punctuation_chars="<>")
        parser.whitespace_split = True
        header = list(parser)
        if header[:1] == ["cat"] and "<<" in header:
            for op, path in zip(header, header[1:]):
                if scripts is not None and op in (">", ">>") and path.endswith(".py"):
                    if op == ">":
                        scripts.discard(path)
                    if writes:
                        scripts.add(path)
            writes = False
        if scripts:
            argv = shlex.split(lines[-1])
            if argv[:1] in (["python"], ["python3"]):
                path = next((s for s in argv[1:] if not s.startswith("-")), None)
                writes |= path in scripts and "-c" not in argv and "-m" not in argv
    except ValueError:
        pass  # A multiline inline command can span quoted lines.
    if not writes:
        return ""
    return ("Dara workbook review: once written, reopen the output. Check for breaks in repeated "
            "formulas by translating an adjacent formula's relative references to each edited position. "
            "Review constants or new adjustments at the edges of a series. "
            "Reconcile related rows against the original inputs. Keep exceptions only if supported "
            "by the task or workbook, and preserve existing entries.\n")


def exhausted_pair(turn):
    """Only two paid, actionless truncations. A declined or failed tool is not a truncation."""
    attempts = turn["attempts"]
    usage = turn.get("usage") or {}
    return (turn["status"] == "failed" and turn["adapter_attempts"] == 2
            and [a["max_output_tokens"] for a in attempts] == [2048, 8192]
            and attempts[1].get("recovery_notice")
            and all(a.get("error") in {"no_text_or_tool", "truncated_arguments"}
                    and a.get("output_limit_reached")
                    and a.get("usage", {}).get("output_tokens") == a["max_output_tokens"]
                    for a in attempts)
            and usage.get("tool_calls") == 0 and usage.get("model_calls") == 2
            and usage.get("output_tokens") == 2048 + 8192
            and usage["total_tokens"] + 2048 < attempts[0]["remaining_tokens"])


def recovery_step(review_sent, scripts, left):
    """Give one small next step. Command syntax cannot establish file state."""
    if left == 2:
        return "Use this call to check the output. Submit only if all edits are complete and verified."
    if review_sent:
        return ("An earlier command suggests a possible save. Reopen the output to check one edit or "
                "repair one mismatch. Submit if already complete and checked.")
    if scripts:
        return ("Check the staged script and any existing output before continuing. "
                "Finish just one section or run the script if ready.")
    return ("Check for existing output before replacing work. Save one supported edit or stage "
            "just its script section. If blocked, inspect only the missing fact.")


def specs():
    from harness.contracts import ToolSpec

    def tool(name, description, fields):
        return ToolSpec(name=name, description=description, read_only=name == "view_xlsx",
                        side_effects=name != "view_xlsx",
                        input_schema={"type": "object", "properties": fields, "required": list(fields),
                                      "additionalProperties": False})
    return [
        tool("bash", "Run one shell command in the isolated spreadsheet agent container. "
             "Use only the string field command. No extra arguments.",
             {"command": {"type": "string"}}),
        tool("view_xlsx", "Inspect the workbook. Use only argv, a list of strings after view_xlsx, "
             "for example [\"input.xlsx\", \"list\"].",
             {"argv": {"type": "array", "items": {"type": "string"}}}),
        tool("submit", "Submit the saved workbook after verifying requested changes and checking for "
             "unintended edits. No arguments.", {}),
    ]


async def run(reader, writer, max_calls=50):
    from environments.benchmarks.harness_product import paper_deepseek
    from environments.benchmarks.harness_product.interactive_worker import native_context, native_worker
    from environments.benchmarks.harness_product.personal_common import formal_model
    from environments.benchmarks.harness_product.product import selected_model
    from harness.runtime.messages import Message, ToolCallPart, tool_result
    from harness.runtime.models.base import ModelError, estimate_tokens
    from harness.runtime.models.openai_chat import OpenAIChatAdapter

    if selected_model() != paper_deepseek.MODEL or not os.getenv(paper_deepseek.KEY):
        raise ValueError("DeepSeek profile required")
    records, routes, messages = [], [], []
    pending = None
    review_sent = False
    scripts = set()
    # Only the same provider's tool-call loop needs its native echo fields.
    # Keep them out of Worker receipts and the process-to-sandbox protocol.
    native = {}
    first_kept = 1
    last_input = None
    catalog = specs()
    policy = {"role": "system", "content": (
        f"Dara can make up to {max_calls} model requests, including retries. "
        "Use exactly one native tool call per response, not text or JSON in the reply body. "
        "Make progress with short commands. For a long script, write it to disk in small sections using bash, "
        "execute it, and save the edited workbook as you go. Reopen the actual output and compare it with "
        "the original. Check changed formulas, references and formatting, and look for requested changes "
        "that are still missing. File existence or a successful command alone cannot verify the edits. "
        "Reserve a separate request to call submit after verification."
    )}
    async with formal_model(max_calls) as model:
        def guard(role):
            if role != "agent" or len(model.calls) >= max_calls:
                raise ModelError("Dara request budget exhausted")

        async def decide(view, *, worker_context, max_output_tokens):
            nonlocal pending, first_kept, last_input
            # Keep ordinary turns small. Only the existing native retry of a
            # billed, actionless truncation may use the full reservation.
            recovery = bool(attempts and attempts[-1].get("output_limit_reached")
                            and attempts[-1].get("error") in {"no_text_or_tool", "truncated_arguments"})
            reservation = max_output_tokens
            left = max_calls - len(model.calls)
            final = left == 1
            reserve_retry = not attempts and not aborted and not final
            if not recovery:
                max_output_tokens = min(2048, max_output_tokens)
            attempt = {"max_output_tokens": max_output_tokens, "remaining_requests": left}
            if final:
                attempt["submit_only"] = True
            attempts.append(attempt)
            history = view["messages"]
            start = first_kept
            if aborted and not final:
                # Compress only this stalled decision. Keep whole native pairs,
                # then restore older evidence for the next real observation.
                actions = [i for i in range(start, len(history)) if history[i]["role"] == "assistant"]
                if len(actions) > 2:
                    start = actions[-2]
            while True:
                wire = [policy, history[0]]
                if start > 1:
                    wire.append({"role": "user", "content": (
                        "Dara omitted older exchanges for this decision. Check sandbox files for prior work."
                    )})
                    attempt["history_omitted"] = start - 1
                wire.extend(history[i] | {"native": native[i]} if i in native else history[i]
                            for i in range(start, len(history)))
                if aborted:
                    wire.append({"role": "user", "kind": "budget_reminder", "content": (
                        f"Dara requests left including this one: {left}. Both previous replies were truncated. "
                        "Neither attempt ran a command. The last real observation and saved files still apply. "
                        + (review_reminder(left) if final else
                           "Make one short tool call. " + recovery_step(review_sent, scripts, left))
                    )})
                elif final and (len(attempts) > 1 or len(history) == 1):
                    # A retry can itself be the final paid request. Preserve
                    # the historical observation and supersede its old count.
                    wire.append({"role": "user", "kind": "budget_reminder", "content": review_reminder(1)})
                elif recovery:
                    wire.append({"role": "user", "kind": "budget_reminder", "content": (
                        "Dara runtime notice: the previous response hit its limit without a complete tool call. "
                        "Nothing ran on that attempt. Return one short, complete tool call now. "
                        "Split longer work into separate commands using files in the sandbox."
                    )})
                    attempt["recovery_notice"] = True
                try:
                    ctx = native_context(worker_context, wire, catalog, "Complete the supplied spreadsheet task.")
                    # Numeric workbook output can cost far more than one token
                    # per three characters. Calibrate against the last request.
                    estimate = estimate_tokens(ctx.messages, catalog)
                    projected = estimate
                    if last_input:
                        measured, prior = last_input
                        projected = max(estimate, (estimate * measured + prior - 1) // prior)
                    remaining = ctx.remaining_budget.total_tokens
                    if aborted:
                        remaining = min(remaining, aborted["attempts"][0]["remaining_tokens"]
                                        - aborted["usage"]["total_tokens"])
                    attempt.update(estimate=estimate, projected=projected, remaining_tokens=remaining)
                    needed = projected + max_output_tokens
                    if reserve_retry:
                        needed += projected + reservation
                    if needed > remaining:
                        raise ModelError("SSB transcript would exceed the Worker turn budget")
                    break
                except ModelError:
                    # Compress only whole older interactions. Preserve the
                    # original task and the most recent action and observation.
                    cut = (start + len(history)) // 2
                    if cut < len(history) and history[cut]["role"] == "tool":
                        cut += 1
                    if cut <= start or cut >= len(history):
                        attempt["error"] = "transcript_budget"
                        raise
                    start = cut
                    if not aborted:
                        first_kept = start
            provider = model.adapter
            diagnostic = isinstance(provider, OpenAIChatAdapter)
            if diagnostic:
                prior = provider.describe_actionless_length
                provider.describe_actionless_length = True
            try:
                step = await model.next_step(ctx, max_output_tokens=max_output_tokens)
            except ModelError as exc:
                attempt["error"] = ("no_text_or_tool" if "returned neither text nor tool calls" in exc.message
                                    else "provider_or_parse")
                if exc.usage:
                    attempt["usage"] = exc.usage.model_dump(mode="json")
                    if exc.usage.input_tokens:
                        last_input = (exc.usage.input_tokens, estimate)
                    attempt["output_limit_reached"] = bool(max_output_tokens and
                                                          exc.usage.output_tokens >= max_output_tokens)
                if (reserve_retry and exc.details.get("actionless_length") is True
                        and exc.details.get("responded") is True and exc.status_code is None
                        and attempt.get("output_limit_reached")):
                    raise ModelError("request a shorter sheet action", retryable=True,
                                     usage=exc.usage, responded=True) from None
                if (aborted or final) and exc.retryable:
                    raise ModelError("no retry slot", usage=exc.usage, status_code=exc.status_code,
                                     responded=exc.details.get("responded")) from None
                raise
            finally:
                if diagnostic:
                    provider.describe_actionless_length = prior
            attempt["finish_reason"] = ((step.message or {}).get("native") or {}).get("finish_reason")
            attempt["model"] = step.model
            if step.usage.input_tokens:
                last_input = (step.usage.input_tokens, estimate)
            parts = (step.message or {}).get("tool_calls", [])
            if (parts and all(part.get("invalid") for part in parts)
                    and attempt["finish_reason"] == "length" and step.usage.output_tokens >= max_output_tokens):
                attempt.update(error="truncated_arguments", output_limit_reached=True,
                               usage=step.usage.model_dump(mode="json"))
                raise ModelError("truncated SSB action", retryable=reserve_retry, usage=step.usage, responded=True)
            valid = len(step.tool_calls) == 1 and not any(c.get("invalid") for c in parts)
            if final and not (valid and step.tool_calls[0].tool == "submit" and step.tool_calls[0].args == {}):
                # Enforce at the decision boundary, without hiding tools or
                # issuing a submit on behalf of an unready assistant.
                attempt["error"] = "final_submit_required"
                raise ModelError("final request did not explicitly submit", usage=step.usage, responded=True)
            if not valid:
                attempt["error"] = "invalid_arguments" if len(step.tool_calls) == 1 else "not_one_action"
                return {}, step
            call, = step.tool_calls
            if call.native_call_id:
                pending = (ToolCallPart(id=call.native_call_id, name=call.tool, args=call.args),
                           (step.message or {}).get("native"))
            return {"name": call.tool, "args": call.args}, step

        async with native_worker(model.model, guard, records, routes,
                                 max_output_tokens=retry_reservation(model.adapter)) as deliver:
            for line in reader:
                data = json.loads(line)
                left = max_calls - len(model.calls)
                text = (f"Dara requests left including this one: {left}.\n" + review_reminder(left) + observation(data)
                        if messages else data["instruction"])
                review = ""
                if pending is not None and "error" not in data:
                    part, echo = pending
                    review = "" if review_sent else workbook_review(part, data, left, scripts)
                    if review:
                        text = review + text
                        review_sent = True
                    native[len(messages)] = echo
                    messages.append(Message(role="assistant", tool_calls=[part]).to_dict())
                    messages.append(tool_result(part.id, part.name, text, is_error=bool(data.get("exit_code"))))
                else:
                    # A rejected action never reached the sandbox. Do not turn
                    # it into an example tool call or a fabricated result.
                    messages.append(dict(role="user", content=text))
                pending = None
                aborted = None
                while True:
                    attempts = []
                    before = len(records)
                    try:
                        choice = await deliver("agent", {"messages": messages}, decide)
                    except RuntimeError:
                        record = records[-1] if len(records) > before else {}
                        turn = {k: record.get(k) for k in ("status", "usage", "adapter_attempts", "model_errors")}
                        turn.update(verified=False, attempts=attempts, requests_used=len(model.calls))
                        if not aborted and len(model.calls) < max_calls and exhausted_pair(turn):
                            # No sandbox step, fake receipt or reset of the
                            # request count. Spend one remaining ordinary call.
                            aborted = turn
                            continue
                    else:
                        turn = records[-1]
                        turn.update(attempts=attempts, requests_used=len(model.calls))
                    if aborted:
                        turn["aborted_turn"] = aborted
                    if review:
                        turn["workbook_review"] = True
                    reply = {"verified": turn["verified"], "turn": turn}
                    if turn["verified"]:
                        reply["decision"] = choice
                    print(json.dumps(reply), file=writer, flush=True)
                    if not turn["verified"]:
                        return
                    break


if __name__ == "__main__":
    from contextlib import redirect_stdout
    tree = Path(__file__).resolve().parents[3]
    sys.path.extend([str(tree/"src"), str(tree)])
    output = sys.stdout
    with redirect_stdout(sys.stderr):
        asyncio.run(run(sys.stdin, output))
