"""One bounded Chat Completions judge, independent from the Dara solver."""
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx

if __package__:
    from . import paper_deepseek, paper_penguin
    from .paper_models import ModelMismatch, checked_model
else:  # Isolated PersonaMem scorer, launched by filename.
    import paper_deepseek, paper_penguin
    from paper_models import ModelMismatch, checked_model


class Judge:
    def __init__(self, key, out, limit, model, *, penguin=False, deepseek=False, gdpval=False):
        self.deepseek = deepseek
        self.deepseek_max_tokens = (paper_deepseek.GDPVAL_JUDGE_MAX_TOKENS if gdpval
                                    else paper_deepseek.ROLE_MAX_TOKENS)
        self.penguin = penguin
        self.key, self.out, self.limit, self.model = key, out, limit, model
        self.calls = 0
        self.failed = False

    def query_llm(self, prompt):
        return self(prompt)

    def __call__(self, prompt, system=None):
        if self.failed or self.calls >= self.limit:
            self.failed = True
            raise RuntimeError("judge stopped")
        self.calls += 1
        self.failed = True
        messages = ([dict(role="system", content=system)] if system else []) + [dict(role="user", content=prompt)]
        with (self.out / "judge-attempts.txt").open("a", encoding="ascii") as f:
            f.write(sha256(json.dumps(messages).encode()).hexdigest() + "\n")
        try:
            with httpx.Client(trust_env=self.penguin, timeout=120, follow_redirects=False) as client:
                if self.deepseek:
                    payload = paper_deepseek.role_reply(client, self.key, self.model, messages, "low",
                                                        max_tokens=self.deepseek_max_tokens)
                elif self.penguin:
                    payload = paper_penguin.role_reply(client, self.key, self.model, messages, "low")
                else:
                    response = client.post("https://api.openai.com/v1/chat/completions",
                                           headers={"Authorization": "Bearer " + self.key},
                                           json=dict(model=self.model, messages=messages, max_completion_tokens=6000,
                                                     reasoning_effort="low", response_format={"type": "json_object"}))
                    response.raise_for_status()
                    payload = response.json()
                    payload["model_receipt"] = checked_model(self.model, payload)
                choice = payload["choices"][0]
                raw = choice["message"]["content"]
                if choice["finish_reason"] != "stop" or not isinstance(json.loads(raw), dict):
                    raise ValueError("invalid judge verdict")
        except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError) as exc:
            if isinstance(exc, ModelMismatch):
                with (self.out / "judge-failures.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"attempt": self.calls, "model_receipt": exc.receipt}) + "\n")
            if isinstance(exc, paper_deepseek.InvalidRoleResponse):
                with (self.out / "judge-failures.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"attempt": self.calls, "max_tokens": self.deepseek_max_tokens,
                                        "finish_reason": exc.finish_reason, "usage": exc.usage}) + "\n")
            raise RuntimeError("judge request or response failed") from exc
        with (self.out / "judge-usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"model": self.model, "reported_model": payload.get("model"),
                                "model_receipt": payload["model_receipt"],
                                "usage": payload.get("usage"), "response": raw}) + "\n")
        self.failed = False
        return raw


METRICS = {"chatbot_personalized_response": ("pr_query_score_0_10", 10),
           "new_suggestions_chatbot": ("alignment_score", 3),
           "personal_qa_hallucination": ("abstention_quality_0_10", 10)}


def persona_metric(task, metrics):
    key, maximum = METRICS[task]
    value = metrics.get(key)
    if (type(value) not in (int, float) or not 0 <= value <= maximum
            or any(k.endswith("judge_error") and v for k, v in metrics.items())
            or (task == "chatbot_personalized_response" and
                type(metrics.get("pr_primary_dim_score")) not in (float, int))):
        raise ValueError("missing PersonaMem-v3 verdict")
    result = {"metric": key, "value": value, "maximum": maximum}
    if task == "chatbot_personalized_response":
        # Keep the legacy score for longitudinal comparisons. The pinned upstream
        # task_registry uses pref_align_gated for its separate headline.
        alignment = metrics.get("pr_preference_alignment_score")
        gates = ("pr_privacy_leak_violated", "pr_avoid_leak_violated", "pr_stale_preference_use_violated")
        if (type(alignment) not in (int, float) or not 0 <= alignment <= 10
                or any(metrics.get(k) not in (0, 1) for k in gates)):
            raise ValueError("missing PersonaMem-v3 verdict")
        blocked = (any(metrics[k] for k in gates) or metrics.get("non_substantive_response")
                   or metrics.get("response_is_substantive") == 0)
        result["pref_align_gated_percent"] = 0.0 if blocked else 10.0 * alignment
    return result


def grade_persona(root, case, run, out, key, model, limit, *, penguin=False, deepseek=False):
    from .batch_memory_grade import _saved_reply, _persona_task
    from .personal_m2_persona import export_replay

    user, query, task, cutoff, _ = _persona_task(root, case)
    evidence = json.loads((run / "result.json").read_bytes())
    response = _saved_reply(evidence, "personamem-v3", case)
    if (evidence["coverage"]["history_cut"] != cutoff or evidence["coverage"]["task_type"] != task
            or evidence["runs"][0]["reply"].get("preview_truncated")):
        raise ValueError("unbound PersonaMem-v3 response")
    export_replay(out, [dict(user_id=user, query_id=query, task=task, agent_response=response, status="ok")])
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    env["DARA_EVAL_JUDGE_KEY"] = key
    if deepseek:
        env["DARA_EVAL_JUDGE_PROVIDER"] = "deepseek"
    elif penguin:
        env["DARA_EVAL_JUDGE_PROVIDER"] = "penguin"
        env.update({k: os.environ[k] for k in ("HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") if k in os.environ})
    with (out / "replay.log").open("xb") as log:
        subprocess.run([sys.executable, "-E", "-s", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                        str(root), str(out), user, model, str(limit)],
                       cwd=out, env=env, timeout=limit * 130 + 120, stdout=log, stderr=subprocess.STDOUT, check=True)
    path, = (out / "replay").rglob("results.csv")
    with path.open(encoding="utf-8-sig", newline="") as file:
        row, = csv.DictReader(file)
    if (row["status"], row["user_id"], row["query_id"], row["task_type"], row["agent_response"]) != (
            "ok", user, query, task, response):
        raise ValueError("PersonaMem-v3 replay changed prediction")
    return persona_metric(task, json.loads(row["metrics_json"]))


if __name__ == "__main__":
    from personal_m2_persona_score import replay_pinned

    root, out, user, model, limit = sys.argv[1:]
    provider = os.environ.pop("DARA_EVAL_JUDGE_PROVIDER", "")
    judge = Judge(os.environ.pop("DARA_EVAL_JUDGE_KEY"), Path(out), int(limit), model,
                  penguin=provider == "penguin", deepseek=provider == "deepseek")
    result = replay_pinned(str(Path(root) / "upstream"), str(Path(root) / "backend"),
                           str(Path(out) / "upstream-replay"), str(Path(out) / "replay"), user, judge)
    if judge.failed:
        raise RuntimeError("PersonaMem-v3 judge failed or exhausted its budget")
    raise SystemExit(result)
