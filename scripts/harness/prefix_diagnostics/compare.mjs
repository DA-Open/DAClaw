import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";
import { compareContextPrefix } from "./upstream/prefix-comparator.ts";

function hasCaptureIdentity(call) {
  const keys = ["callId", "providerId", "modelId", "apiId", "scope", "actor",
    "conversation", "task", "runnerAttempt"];
  return keys.every((name) => typeof call[name] === "string" && call[name].trim().length > 0)
    && Number.isSafeInteger(call.captureEpoch) && call.captureEpoch >= 0;
}

// The source has no scope/Conversation/Task IDs. Own that policy at the boundary.
function guarded(current, previous, mode) {
  if (!current || current.status !== 200) return { relation: "FAILED_CALL" };
  if (!hasCaptureIdentity(current)) return { relation: "NOT_COMPARABLE", reason: "MISSING_IDENTITY" };
  if (!previous) return compareContextPrefix(current, undefined);
  if (previous.status !== 200) return { relation: "FAILED_BASELINE" };
  if (!hasCaptureIdentity(previous)) return { relation: "NOT_COMPARABLE", reason: "MISSING_IDENTITY" };
  if (current.scope !== previous.scope || current.actor !== previous.actor) return { relation: "OWNER_BOUNDARY" };
  if (current.conversation !== previous.conversation) return { relation: "CONVERSATION_BOUNDARY" };
  const cross = current.task !== previous.task;
  if (cross && mode !== "cross_task_same_conversation") return { relation: "TASK_BOUNDARY" };
  if (!cross && current.runnerAttempt !== previous.runnerAttempt) {
    if (current.captureEpoch === previous.captureEpoch) return { relation: "RESUME_BOUNDARY" };
  }
  let result = compareContextPrefix(current, previous);
  // A comparable result means both bodies parsed successfully. Upstream does not
  // cover this policy field, so decline on structural changes to it.
  if (result.baselineCallId !== undefined && !isDeepStrictEqual(
    JSON.parse(current.requestJson).prompt_cache_options,
    JSON.parse(previous.requestJson).prompt_cache_options,
  )) {
    result = { relation: "NOT_COMPARABLE", reason: "PROMPT_CACHE_OPTIONS_CHANGED" };
  }
  return cross ? { ...result, scope: "explicit_cross_task_same_conversation" } : result;
}

const base = { callId: "a", providerId: "local-a", modelId: "m", apiId: "openai-responses",
  captureEpoch: 1, scope: "u", actor: "a", conversation: "c", task: "t", runnerAttempt: "a1",
  status: 200, requestJson: '{"tools":[{"name":"query"}],"instructions":"fixed","input":[{"role":"user","content":"a"}]}' };

function vector(label, current, previous, expected, mode) {
  const result = guarded(current, previous, mode);
  assert.deepEqual(result, expected, label);
  return { label, ...result };
}

function withOptions(options) {
  return { ...base, requestJson: JSON.stringify({ ...JSON.parse(base.requestJson), prompt_cache_options: options }) };
}

const options = withOptions({ fixture_window: "a", fixture_enabled: true });
const changedOptions = withOptions({ fixture_window: "b", fixture_enabled: true });
const declinedOptions = { relation: "NOT_COMPARABLE", reason: "PROMPT_CACHE_OPTIONS_CHANGED" };
assert.equal(compareContextPrefix(changedOptions, options).relation, "IDENTICAL");

const controls = [
  vector("missing current owner", { ...base, actor: undefined }, base,
    { relation: "NOT_COMPARABLE", reason: "MISSING_IDENTITY" }),
  vector("missing previous capture epoch", base, { ...base, captureEpoch: undefined },
    { relation: "NOT_COMPARABLE", reason: "MISSING_IDENTITY" }),
  vector("identical", { ...base, callId: "b" }, base, { relation: "IDENTICAL", baselineCallId: "a" }),
  vector("append", { ...base, requestJson: '{"tools":[{"name":"query"}],"instructions":"fixed","input":[{"role":"user","content":"a"},{"role":"assistant","content":"b"}]}' },
    base, { relation: "APPEND_ONLY", baselineCallId: "a" }),
  vector("tool change precedes manifest and transcript", { ...base, requestJson: '{"tools":[{"name":"read"}],"instructions":"new","input":[]}' },
    base, { relation: "DIVERGED", baselineCallId: "a", firstDifferencePointer: "/tools/0/name" }),
  vector("invalid json", { ...base, requestJson: "{" }, base, { relation: "NOT_COMPARABLE" }),
  vector("failed call", { ...base, status: 429 }, base, { relation: "FAILED_CALL" }),
  vector("failed baseline", base, { ...base, status: 429 }, { relation: "FAILED_BASELINE" }),
  vector("different account", { ...base, actor: "b" }, base, { relation: "OWNER_BOUNDARY" }),
  vector("different scope", { ...base, scope: "second" }, base, { relation: "OWNER_BOUNDARY" }),
  vector("different conversation", { ...base, conversation: "c2" }, base, { relation: "CONVERSATION_BOUNDARY" }, "cross_task_same_conversation"),
  vector("default task boundary", { ...base, task: "t2" }, base, { relation: "TASK_BOUNDARY" }),
  vector("explicit same-conversation task comparison", { ...base, task: "t2" }, base,
    { relation: "IDENTICAL", baselineCallId: "a", scope: "explicit_cross_task_same_conversation" }, "cross_task_same_conversation"),
  vector("different route", { ...base, providerId: "local-b" }, base, { relation: "EPOCH_START", epochReason: "PROVIDER_CHANGED" }),
  vector("different model", { ...base, modelId: "backup" }, base, { relation: "EPOCH_START", epochReason: "MODEL_CHANGED" }),
  vector("different protocol", { ...base, apiId: "openai-completions" }, base, { relation: "EPOCH_START", epochReason: "API_CHANGED" }),
  vector("resume without verified capture epoch", { ...base, runnerAttempt: "b" }, base, { relation: "RESUME_BOUNDARY" }),
  vector("resumed capture epoch", { ...base, runnerAttempt: "b", captureEpoch: 2 }, base,
    { relation: "EPOCH_START", epochReason: "CAPTURE_RESUMED" }),
  vector("changed cache policy", { ...base, requestJson: '{"tools":[{"name":"query"}],"instructions":"fixed","input":[{"role":"user","content":"a"}],"prompt_cache_key":"changed"}' },
    base, { relation: "EPOCH_START", epochReason: "CACHE_POLICY_CHANGED" }),
  vector("only prompt_cache_options value changed", changedOptions, options, declinedOptions),
  vector("prompt_cache_options appeared", options, base, declinedOptions),
  vector("prompt_cache_options key order changed", withOptions({ fixture_enabled: true, fixture_window: "a" }),
    options, { relation: "IDENTICAL", baselineCallId: "a" }),
];

const input = JSON.parse(readFileSync(0, "utf8"));
const comparisons = input.map(({ id, current, baseline, mode }) => ({
  id, ...guarded(current, baseline, mode),
}));
process.stdout.write(JSON.stringify({ controls, comparisons }));
